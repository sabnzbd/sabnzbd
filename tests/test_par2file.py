#!/usr/bin/python3 -OO
# Copyright 2007-2026 by The SABnzbd-Team (sabnzbd.org)
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA  02110-1301, USA.

"""
Testing SABnzbd par2 parsing
"""

import hashlib
import logging
import os
import pickle
import random
import unicodedata
import zlib
from array import array
from types import SimpleNamespace
from unittest import mock

import pytest

from sabnzbd.par2file import (
    PAR_CREATOR_ID,
    PAR_FILE_ID,
    PAR_MAIN_ID,
    PAR_PKT_ID,
    PAR_RECOVERY_SLICE_ID,
    PAR_SLICE_ID,
    PAR_UNICODE_FILE_ID,
    FilePar2Info,
    analyse_par2,
    match_par2_blocks,
    par2_block_matches,
    parse_par2_file,
    uncovered_blocks,
)
from tests.testhelper import SAB_DATA_DIR

# TODO: Add testing for edge cases, such as non-unique md5of16k or broken par files


class TestPar2Parsing:
    @pytest.mark.parametrize("packet_length", [0, 4, 8, 12, 16, 20, 22, 24, 28, 32, 60, 2**20, 2**62, 2**64 - 4])
    def test_invalid_packet_length_does_not_consume_following_packets(self, tmp_path, packet_length):
        source_path = os.path.join(SAB_DATA_DIR, "par2file", "basic_16k.par2")
        with open(source_path, "rb") as source:
            valid_packets = source.read()

        malformed_path = tmp_path / "malformed.par2"
        # Too short, not a multiple of 4 or larger than the file: scanning resumes right after the header
        malformed_path.write_bytes(PAR_PKT_ID + packet_length.to_bytes(8, "little") + valid_packets)

        set_id, table = parse_par2_file(str(malformed_path), {})
        assert set_id == "69af2273e8fa0b4d811b56d02a9c4b59"
        assert list(table) == ["rss_feed_test.xml"]

    def test_minimum_length_creator_packet_is_accepted(self, tmp_path, caplog):
        source_path = os.path.join(SAB_DATA_DIR, "par2file", "basic_16k.par2")
        with open(source_path, "rb") as source:
            valid_packets = source.read()

        # A 64-byte Creator has no body, but its checksum still covers the set ID and packet type.
        creator_data = valid_packets[32:48] + PAR_CREATOR_ID
        creator_packet = PAR_PKT_ID + (64).to_bytes(8, "little") + hashlib.md5(creator_data).digest() + creator_data
        assert len(creator_packet) == 64
        creator_path = tmp_path / "creator_64.par2"
        creator_path.write_bytes(creator_packet + valid_packets)

        with caplog.at_level(logging.DEBUG):
            set_id, table = parse_par2_file(str(creator_path), {})

        assert set_id == "69af2273e8fa0b4d811b56d02a9c4b59"
        assert list(table) == ["rss_feed_test.xml"]
        assert "Par2-creator of creator_64.par2 is: " in (record.getMessage() for record in caplog.records)

    @staticmethod
    def _fixture_packets() -> dict[bytes, bytes]:
        """The packets of basic_16k.par2, by type"""
        with open(os.path.join(SAB_DATA_DIR, "par2file", "basic_16k.par2"), "rb") as source:
            data = source.read()
        packets = {}
        while data:
            length = int.from_bytes(data[8:16], "little")
            packets[data[48:64]] = data[:length]
            data = data[length:]
        return packets

    @staticmethod
    def _packet(set_id: bytes, packet_type: bytes, body: bytes) -> bytes:
        body += b"\0" * (-len(body) % 4)
        data = set_id + packet_type + body
        return PAR_PKT_ID + (32 + len(data)).to_bytes(8, "little") + hashlib.md5(data).digest() + data

    def _unicode_filename_packet(self, name: bytes) -> bytes:
        filedesc = self._fixture_packets()[PAR_FILE_ID]
        return self._packet(filedesc[32:48], PAR_UNICODE_FILE_ID, filedesc[64:80] + name)

    def _with_unicode_filename(self, tmp_path, name: bytes):
        """basic_16k.par2 with a Unicode Filename packet for its file appended"""
        unicode_path = tmp_path / "unicode.par2"
        unicode_path.write_bytes(b"".join(self._fixture_packets().values()) + self._unicode_filename_packet(name))
        return str(unicode_path)

    def test_unicode_filename_packet_names_the_file(self, tmp_path):
        md5of16k = {}
        _, table = parse_par2_file(self._with_unicode_filename(tmp_path, "Café feed.xml".encode("utf-16-le")), md5of16k)
        assert list(table) == ["Café feed.xml"]
        assert list(md5of16k.values()) == ["Café feed.xml"]

    def test_unicode_filename_is_nfc_normalized(self, tmp_path):
        name = unicodedata.normalize("NFD", "Café feed.xml")
        _, table = parse_par2_file(self._with_unicode_filename(tmp_path, name.encode("utf-16-le")), {})
        assert list(table) == [unicodedata.normalize("NFC", name)]

    def test_unicode_filename_packet_that_is_not_utf16_is_discarded(self, tmp_path):
        # A lone surrogate
        _, table = parse_par2_file(self._with_unicode_filename(tmp_path, b"\x00\xd8"), {})
        assert list(table) == ["rss_feed_test.xml"]

    def test_large_file_reads_the_unicode_filename_packets_before_stopping(self, tmp_path, caplog):
        # As par2 lays out a volume: the critical packets sorted by type and spread among the
        # recovery packets, then repeated
        packets = self._fixture_packets()
        filedesc = packets[PAR_FILE_ID]
        recovery = self._packet(filedesc[32:48], PAR_RECOVERY_SLICE_ID, (0).to_bytes(4, "little") + b"\0" * 64)
        volume = tmp_path / "large.vol0+1.par2"
        volume.write_bytes(
            filedesc
            + packets[PAR_SLICE_ID]
            + packets[PAR_MAIN_ID]
            + recovery
            + self._unicode_filename_packet("Café feed.xml".encode("utf-16-le"))
            + filedesc
            + packets[PAR_CREATOR_ID]
        )

        with mock.patch("sabnzbd.par2file.SCAN_LIMIT", 0), caplog.at_level(logging.DEBUG):
            _, table = parse_par2_file(str(volume), {})

        assert list(table) == ["Café feed.xml"]
        # The scan stopped at the repeated packet
        assert not any("Par2-creator" in record.getMessage() for record in caplog.records)

    def test_recovery_packets_are_not_hashed(self, tmp_path):
        packets = self._fixture_packets()
        filedesc = packets[PAR_FILE_ID]
        recovery = self._packet(filedesc[32:48], PAR_RECOVERY_SLICE_ID, (0).to_bytes(4, "little") + b"\0" * 64)
        volume = tmp_path / "set.vol0+1.par2"
        volume.write_bytes(recovery + b"".join(packets.values()) + recovery)

        with mock.patch("sabnzbd.par2file.hashlib.md5", wraps=hashlib.md5) as md5:
            _, table = parse_par2_file(str(volume), {})

        assert list(table) == ["rss_feed_test.xml"]
        assert md5.call_count == len(packets)

    @pytest.mark.parametrize("chunk", [8, 2**16])
    @pytest.mark.parametrize("garbage", range(1, 17))
    def test_packets_are_found_after_garbage_of_any_length(self, tmp_path, chunk, garbage):
        shifted = tmp_path / "shifted.par2"
        shifted.write_bytes(b"\xff" * garbage + b"".join(self._fixture_packets().values()))

        with mock.patch("sabnzbd.par2file.PACKET_SEARCH_CHUNK", chunk):
            set_id, table = parse_par2_file(str(shifted), {})

        assert set_id == "69af2273e8fa0b4d811b56d02a9c4b59"
        assert list(table) == ["rss_feed_test.xml"]

    def test_a_damaged_packet_does_not_hide_the_packets_its_length_covers(self, tmp_path):
        valid_packets = b"".join(self._fixture_packets().values())
        # A header whose length takes in every packet after it, and whose checksum fails
        damaged = PAR_PKT_ID + (64 + len(valid_packets)).to_bytes(8, "little") + b"\0" * 48
        damaged_path = tmp_path / "damaged.par2"
        damaged_path.write_bytes(damaged + valid_packets)

        set_id, table = parse_par2_file(str(damaged_path), {})

        assert set_id == "69af2273e8fa0b4d811b56d02a9c4b59"
        assert list(table) == ["rss_feed_test.xml"]

    def test_packets_of_another_recovery_set_are_ignored(self, tmp_path):
        packets = self._fixture_packets()
        main = packets[PAR_MAIN_ID]
        # The same Main packet in another set, with a block size of its own
        other_main = self._packet(b"\x11" * 16, PAR_MAIN_ID, (4096).to_bytes(8, "little") + main[72:])
        mixed = tmp_path / "mixed.par2"
        mixed.write_bytes(b"".join(packets.values()) + other_main)

        set_id, table = parse_par2_file(str(mixed), {})
        expected_set_id, expected = parse_par2_file(os.path.join(SAB_DATA_DIR, "par2file", "basic_16k.par2"), {})
        assert set_id == expected_set_id
        assert table["rss_feed_test.xml"].blocksize == expected["rss_feed_test.xml"].blocksize

    def test_parse_par2_file(self, caplog):
        # To capture the par2-creator, we need to capture the logging
        with caplog.at_level(logging.DEBUG):
            # These files are all <16k so the MD5 of the whole file is the same as the 16k one
            assert (
                "7e926efb97172cbcff9a5b32a6a4df55",
                {
                    "random.bin": FilePar2Info(
                        filename="random.bin",
                        hash16k=b"\xbf\xe0\xe4\x10\xa2#\xf5\xbeN\x7f2\xe5\x9e\xdd\t\x03",
                        filehash=787459617,
                        filesize=5120,
                        blocksize=384000,
                        blockcount=1,
                    )
                },
            ) == parse_par2_file(os.path.join(SAB_DATA_DIR, "deobfuscate_filenames", "rename.par2"), {})
            assert "Par2-creator of rename.par2 is: QuickPar 0.9" in caplog.text
            caplog.clear()

            assert (
                "3ec589bd15a161194e2ec6b8189ec403",
                {
                    "frènch_german_demö.rar": FilePar2Info(
                        filename="frènch_german_demö.rar",
                        hash16k=b",F\x1f3\x83\xe7wa\xf4Q\xb0[\xd9\x9a\xc0\xa1",
                        filehash=13964116,
                        filesize=153,
                        blocksize=156,
                        blockcount=1,
                    )
                },
            ) == parse_par2_file(
                os.path.join(SAB_DATA_DIR, "test_win_unicode", "frènch_german_demö.rar.vol0+1.par2"), {}
            )
            assert "Par2-creator of frènch_german_demö.rar.vol0+1.par2 is: QuickPar 0.9" in caplog.text
            caplog.clear()

            assert (
                "a96d3f9c00d63653d8e2cc171e8c5384",
                {
                    "我喜欢编程.part3.rar": FilePar2Info(
                        filename="我喜欢编程.part3.rar",
                        hash16k=b"\xe0\xab\xe9\x96\xfa\xdc\xba\x07?\xb1\xd4w\t2\xe5\x96",
                        filehash=2849562011,
                        filesize=20480,
                        blocksize=52,
                        blockcount=394,
                    ),
                    "我喜欢编程.part6.rar": FilePar2Info(
                        filename="我喜欢编程.part6.rar",
                        hash16k=b"\xb4\x86t\xf7B\x0bW+\xee-\xfd4z\x03\x05\xd2",
                        filehash=251711255,
                        filesize=1191,
                        blocksize=52,
                        blockcount=23,
                    ),
                    "我喜欢编程.part2.rar": FilePar2Info(
                        filename="我喜欢编程.part2.rar",
                        hash16k=b"\x1f\n\xc8\xf09@A&n\x17ah\xa4\x1dEi",
                        filehash=1866884676,
                        filesize=20480,
                        blocksize=52,
                        blockcount=394,
                    ),
                    "我喜欢编程.part1.rar": FilePar2Info(
                        filename="我喜欢编程.part1.rar",
                        hash16k=b"\x9b\x9cm\xd63\x15\x16\x923\xc9\xd7\x1c\x94\xd8\xd9#",
                        filehash=3178523720,
                        filesize=20480,
                        blocksize=52,
                        blockcount=394,
                    ),
                    "我喜欢编程.part5.rar": FilePar2Info(
                        filename="我喜欢编程.part5.rar",
                        hash16k=b"\x89fu\xd8\x10a\x01Ze\xcb\x04\x0b\ndjr",
                        filehash=4287933540,
                        filesize=20480,
                        blocksize=52,
                        blockcount=394,
                    ),
                    "我喜欢编程.part4.rar": FilePar2Info(
                        filename="我喜欢编程.part4.rar",
                        hash16k=b"8TA\x83\xeb\xc8\xbe\xf58\x95g\x87\n\xa2A\xa1",
                        filehash=3954002734,
                        filesize=20480,
                        blocksize=52,
                        blockcount=394,
                    ),
                },
            ) == parse_par2_file(os.path.join(SAB_DATA_DIR, "unicode_rar", "我喜欢编程.par2"), {})
            assert "Par2-creator of 我喜欢编程.par2 is: Created by par2cmdline version 0.8.1" in caplog.text
            caplog.clear()

    def test_parse_par2_file_16k(self, caplog):
        # Capture logging of the par2-creator
        with caplog.at_level(logging.DEBUG):
            # This file is 18k, so it's md5 of the first 16k is actually different
            md5of16k = {}
            assert (
                "69af2273e8fa0b4d811b56d02a9c4b59",
                {
                    "rss_feed_test.xml": FilePar2Info(
                        filename="rss_feed_test.xml",
                        hash16k=b"'ky\xd7\xd1\xd3wF\xed\x9c\xf7\x9b\x90\x93\x106",
                        filehash=1157097199,
                        filesize=17803,
                        blocksize=384000,
                        blockcount=1,
                    )
                },
            ) == parse_par2_file(os.path.join(SAB_DATA_DIR, "par2file", "basic_16k.par2"), md5of16k)
            assert md5of16k == {b"'ky\xd7\xd1\xd3wF\xed\x9c\xf7\x9b\x90\x93\x106": "rss_feed_test.xml"}
            assert "Par2-creator of basic_16k.par2 is: QuickPar 0.9" in caplog.text
            caplog.clear()

    def test_checksums_that_do_not_cover_the_file_leave_no_block_geometry(self, tmp_path):
        source_path = os.path.join(SAB_DATA_DIR, "par2file", "basic_16k.par2")
        with open(source_path, "rb") as source:
            packets = source.read()

        # One checksum entry more than the file has blocks
        start = packets.index(b"PAR 2.0\x00IFSC") - 48
        length = int.from_bytes(packets[start + 8 : start + 16], "little")
        data = packets[start + 32 : start + length] + b"\0" * 20
        ifsc = PAR_PKT_ID + (32 + len(data)).to_bytes(8, "little") + hashlib.md5(data).digest() + data
        extra_entry = tmp_path / "extra_entry.par2"
        extra_entry.write_bytes(packets[:start] + ifsc + packets[start + length :])

        _, table = parse_par2_file(str(extra_entry), {})
        assert table["rss_feed_test.xml"].blocksize == 0
        assert table["rss_feed_test.xml"].blockcount == 0
        assert table["rss_feed_test.xml"].blockcrcs == array("I")

    def _three_block_set(self, tmp_path) -> str:
        """A set of one 2500 byte file in 1000 byte blocks, with block CRCs 11, 22 and 33"""
        set_id = b"s" * 16
        file_id = b"f" * 16
        main = (1000).to_bytes(8, "little") + (1).to_bytes(4, "little") + file_id
        filedesc = file_id + b"\0" * 16 + b"h" * 16 + (2500).to_bytes(8, "little") + b"data.bin"
        ifsc = file_id + b"".join(b"\0" * 16 + crc.to_bytes(4, "little") for crc in (11, 22, 33))
        path = tmp_path / "set.par2"
        path.write_bytes(
            self._packet(set_id, PAR_MAIN_ID, main)
            + self._packet(set_id, PAR_FILE_ID, filedesc)
            + self._packet(set_id, PAR_SLICE_ID, ifsc)
        )
        return str(path)

    def test_block_crcs_are_kept(self, tmp_path):
        _, table = parse_par2_file(self._three_block_set(tmp_path), {})
        assert table["data.bin"].blockcrcs == array("I", [11, 22, 33])

    def test_block_crcs_are_not_pickled(self, tmp_path):
        _, table = parse_par2_file(self._three_block_set(tmp_path), {})
        par2info = pickle.loads(pickle.dumps(table["data.bin"]))
        assert par2info.blockcrcs == array("I")
        assert par2info.blocksize == 1000
        assert par2info.blockcount == 3

    def test_block_crcs_do_not_affect_equality(self, tmp_path):
        _, table = parse_par2_file(self._three_block_set(tmp_path), {})
        par2info = pickle.loads(pickle.dumps(table["data.bin"]))
        assert par2info == table["data.bin"]

    def test_info_pickled_before_block_crcs_loads(self):
        par2info = FilePar2Info.__new__(FilePar2Info)
        par2info.__setstate__((None, {"filename": "a", "hash16k": b"x", "filesize": 5}))
        assert par2info.blockcrcs == array("I")
        assert par2info.blocksize == 0


class TestAnalysePar2:
    @pytest.mark.parametrize(
        "name, setname, vol, block",
        [
            ("Release.vol07+08.par2", "Release", 7, 8),
            ("Release.vol-01.par2", "Release", 1, 0),
            ("Release.vol-010.par2", "Release", 10, 0),
            ("Release.par2", "Release", 0, 0),
        ],
    )
    def test_name(self, name, setname, vol, block):
        result = analyse_par2(name)
        assert result[0] == setname
        assert int(result[1]) == vol
        assert int(result[2]) == block

    def test_single_number_volume_estimates_blocks_from_size(self):
        assert analyse_par2("Release.vol-02.par2", size=3 * (1000 + 68) + 100, blocksize=1000) == ("Release", 2, 3)
        # Index-only volume, without a block size, and a volume with a start number are not estimated
        assert analyse_par2("Release.vol-01.par2", size=500, blocksize=1000)[2] == 0
        assert analyse_par2("Release.vol-02.par2", size=5000)[2] == 0
        assert analyse_par2("Release.vol07+08.par2", size=99999, blocksize=1000)[2] == 8

    @pytest.mark.parametrize("offset", [0, 12, 68, 2**16 - 60])
    def test_single_number_volume_counts_its_blocks_on_disk(self, tmp_path, offset):
        """An offset can place a recovery marker across two reads"""
        volume = tmp_path / "Release.vol-03.par2"
        with open(os.path.join(SAB_DATA_DIR, "unicode_rar", "我喜欢编程.vol002+04.par2"), "rb") as source:
            volume.write_bytes(b"\0" * offset + source.read())
        assert analyse_par2(volume.name, str(volume)) == ("Release", 3, 4)


class TestUncoveredBlocks:
    """Tests for par2file.uncovered_blocks()."""

    BLOCKSIZE = 1000
    BLOCKCOUNT = 10
    FILESIZE = 9500  # The last block is short and par2 pads it

    def uncovered(self, ranges):
        return uncovered_blocks(ranges, self.BLOCKSIZE, self.BLOCKCOUNT, self.FILESIZE)

    def test_everything_covered(self):
        assert self.uncovered([(0, 9500)]) == 0

    def test_nothing_covered(self):
        assert self.uncovered([]) == self.BLOCKCOUNT

    def test_short_final_block_needs_only_the_bytes_the_file_has(self):
        """Block 9 spans 9000-10000 but the file ends at 9500."""
        assert self.uncovered([(0, 9500)]) == 0
        assert self.uncovered([(0, 9499)]) == 1

    def test_gap_inside_one_block(self):
        assert self.uncovered([(0, 5000), (5100, 9500)]) == 1

    def test_gap_straddling_a_boundary(self):
        assert self.uncovered([(0, 4900), (5100, 9500)]) == 2

    def test_abutting_ranges_merge(self):
        assert self.uncovered([(0, 4000), (4000, 9500)]) == 0

    def test_block_size_decides_the_damage(self):
        """The same lost bytes cost a different number of blocks per geometry."""
        arrived = [(0, 2500), (5000, 9500)]
        assert uncovered_blocks(arrived, 1000, 10, 9500) == 3
        assert uncovered_blocks(arrived, 5000, 2, 9500) == 1


class TestMatchPar2Blocks:
    """Tests for par2file.match_par2_blocks()."""

    BLOCKSIZE = 1000

    @staticmethod
    def data(seed: int, size: int) -> bytes:
        return random.Random(seed).randbytes(size)

    def candidate(self, name: str, data: bytes, blocksize: int = BLOCKSIZE) -> FilePar2Info:
        """The par2 entry of a file, with par2's zero-padded last block"""
        crcs = [
            zlib.crc32(data[start : start + blocksize].ljust(blocksize, b"\0"))
            for start in range(0, len(data), blocksize)
        ]
        return FilePar2Info(name, b"", len(data), blocksize=blocksize, blockcount=len(crcs), blockcrcs=array("I", crcs))

    @staticmethod
    def articles(data: bytes, size: int, blocksize: int, keep, split: bool = True) -> list:
        """The decoded articles of the file, split at the block size as the decoder does,
        or not split when the block size was not known yet"""
        result = []
        for index, begin in enumerate(range(0, len(data), size)):
            end = min(begin + size, len(data))
            if index not in keep:
                continue
            crcs = []
            position = begin
            while position < end:
                piece_end = min((position // blocksize + 1) * blocksize, end)
                crcs.append(zlib.crc32(data[position:piece_end]))
                position = piece_end
            result.append(
                SimpleNamespace(
                    data_begin=begin,
                    data_size=end - begin,
                    decoded_size=end - begin,
                    crc32=zlib.crc32(data[begin:end]),
                    block_size=blocksize if split else 0,
                    block_crcs=array("I", crcs) if split else None,
                )
            )
        return result

    def match(
        self, data: bytes, candidates, size: int = 700, blocksize: int = BLOCKSIZE, keep=None, last=True, split=True
    ):
        """Match the file against the candidates with every article but the first"""
        count = -(-len(data) // size)
        keep = range(1, count) if keep is None else keep
        return match_par2_blocks(
            self.articles(data, size, blocksize, keep, split),
            len(data) if last and count - 1 in keep else None,
            candidates,
        )

    def test_two_unique_matches(self):
        data = self.data(1, 4500)
        expected = self.candidate("one.bin", data)
        assert self.match(data, [self.candidate("other.bin", self.data(2, 4500)), expected]) is expected

    def test_one_unique_match_is_not_enough(self):
        data = self.data(1, 4500)
        candidates = [self.candidate("one.bin", data), self.candidate("other.bin", self.data(2, 4500))]
        # Only block 2 is covered
        assert self.match(data, candidates, size=1000, keep=[2]) is None

    def test_match_shared_by_two_candidates_does_not_count(self):
        data = self.data(1, 3500)
        twin = data[:2000] + self.data(2, 1500)
        candidates = [self.candidate("one.bin", data), self.candidate("twin.bin", twin)]
        # Blocks 1 and 2 are covered, block 1 is the same in both
        assert self.match(data, candidates, size=1000, keep=[1, 2]) is None

    def test_shared_block_does_not_stop_other_unique_matches(self):
        data = self.data(1, 4500)
        twin = data[:2000] + self.data(2, 2500)
        expected = self.candidate("one.bin", data)
        assert self.match(data, [expected, self.candidate("twin.bin", twin)]) is expected

    def test_unique_matches_to_two_candidates(self):
        # The first blocks match one candidate and the last ones another
        one = self.data(1, 4500)
        two = self.data(2, 4500)
        data = one[:2000] + two[2000:]
        assert self.match(data, [self.candidate("one.bin", one), self.candidate("two.bin", two)]) is None

    def test_contradicting_block(self):
        one = self.data(1, 4500)
        data = one[:3000] + self.data(2, 1500)
        assert self.match(data, [self.candidate("one.bin", one)]) is None

    def test_file_longer_than_the_candidate_contradicts(self):
        data = self.data(1, 4500)
        assert self.match(data, [self.candidate("one.bin", data[:3000])], size=1000) is None

    def test_file_ending_past_the_candidate_contradicts(self):
        data = self.data(1, 4700)
        # Blocks 1 to 3 are the same, the candidate ends 200 bytes earlier
        assert self.match(data, [self.candidate("one.bin", data[:4500])], size=1000) is None

    def test_zero_blocks_never_match(self):
        data = self.data(1, 1000) + bytes(2000) + self.data(2, 1500)
        candidates = [self.candidate("zeros.bin", self.data(3, 1000) + bytes(2000) + self.data(4, 1500))]
        # Only the zero blocks 1 and 2 are covered
        assert self.match(data, candidates, size=1000, keep=[1, 2]) is None

    def test_zero_blocks_can_contradict(self):
        one = self.data(1, 4500)
        data = one[:3000] + bytes(1500)
        assert self.match(data, [self.candidate("one.bin", one)]) is None

    def test_non_zero_blocks_match_beside_zero_blocks(self):
        data = self.data(1, 1000) + bytes(2000) + self.data(2, 2500)
        expected = self.candidate("one.bin", data)
        assert self.match(data, [expected, self.candidate("other.bin", self.data(3, 5500))]) is expected

    def test_short_last_block_matches(self):
        data = self.data(1, 3700)
        expected = self.candidate("one.bin", data)
        # Blocks 1 and 3, the last one short
        assert self.match(data, [expected], size=1000, keep=[1, 3]) is expected

    def test_short_last_block_needs_the_last_article(self):
        data = self.data(1, 3700)
        assert self.match(data, [self.candidate("one.bin", data)], size=1000, keep=[1, 3], last=False) is None

    def test_short_last_block_of_another_size(self):
        data = self.data(1, 3700)
        candidate = self.candidate("one.bin", data)
        # The file ends 100 bytes before the candidate does
        assert self.match(data[:3600], [candidate], size=1000, keep=[1, 3]) is None

    def test_two_block_sizes_in_one_job(self):
        small = self.data(1, 4500)
        large = self.data(2, 4500)
        candidates = [self.candidate("small.bin", small, 500), self.candidate("large.bin", large)]
        assert self.match(small, candidates, blocksize=500) is candidates[0]
        assert self.match(large, candidates) is candidates[1]
        # Pieces split at another block size say nothing
        assert self.match(small, [candidates[1]], blocksize=500) is None

    def test_whole_articles_inside_one_block_match(self):
        data = self.data(1, 4500)
        expected = self.candidate("one.bin", data)
        assert (
            self.match(data, [expected, self.candidate("other.bin", self.data(2, 4500))], size=500, split=False)
            is expected
        )

    def test_whole_articles_across_a_block_boundary_say_nothing(self):
        data = self.data(1, 4500)
        assert self.match(data, [self.candidate("one.bin", data)], split=False) is None

    def test_whole_articles_split_at_another_block_size_match(self):
        data = self.data(1, 4500)
        expected = self.candidate("one.bin", data)
        assert self.match(data, [expected], size=500, blocksize=250) is expected

    def test_whole_articles_and_pieces_together(self):
        data = self.data(1, 4500)
        expected = self.candidate("one.bin", data)
        articles = self.articles(data, 500, self.BLOCKSIZE, range(2, 9))
        # Blocks 1 and 2 come from articles decoded before the block size was known
        for article in articles[:4]:
            article.block_size = 0
            article.block_crcs = None
        assert match_par2_blocks(articles, len(data), [expected]) is expected
        assert match_par2_blocks(articles[:4], None, [expected]) is expected

    def test_only_blocks_the_range_touches_count(self):
        data = self.data(1, 4500)
        candidates = [self.candidate("other.bin", self.data(2, 4500)), self.candidate("one.bin", data)]
        articles = self.articles(data, 700, self.BLOCKSIZE, range(1, 7))
        assert par2_block_matches(articles, len(data), candidates, 2100, 2800) == ({1: 1}, {0})
        assert par2_block_matches(articles, len(data), candidates, 1400, 2100) == ({1: 2}, {0})
        assert par2_block_matches(articles, len(data), candidates) == ({1: 4}, {0})
