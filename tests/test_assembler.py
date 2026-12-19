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
tests.test_assembler - Testing functions in assembler.py
"""

import errno
import gc
import os
import threading
import weakref
from types import SimpleNamespace
from typing import NamedTuple, Optional
from unittest import mock
from zlib import crc32

import pytest
import rars
import sabctools

import sabnzbd
from sabnzbd.assembler import Assembler, AssemblerTask, check_encrypted_and_unwanted_files
from sabnzbd.constants import (
    ASSEMBLER_DELAY_FILL,
    ASSEMBLER_MAX_DELAY,
    ASSEMBLER_MAX_IDLE_WRITERS,
    GIGI,
    MEBI,
    Status,
)
from sabnzbd.filesystem import Diskspace
from sabnzbd.misc import pp_to_opts
from sabnzbd.newswrapper import NewsWrapper
from sabnzbd.nzb import Article, NzbFile, NzbObject
from sabnzbd.par2file import FilePar2Info
from tests.testhelper import make_mock_nzo, SAB_DATA_DIR


class TestAssembler:
    @pytest.fixture
    def assembler(self, tmp_path):
        """Prepare a sabnzbd assembler, tmp_path is used because C libraries require a real filesystem."""

        try:
            sabnzbd.Downloader = SimpleNamespace(paused=False)
            sabnzbd.ArticleCache = SimpleNamespace()
            sabnzbd.Assembler = Assembler()

            # Create a minimal NzbObject / NzbFile
            self.nzo = NzbObject("test.nzb")

            admin_path = str(tmp_path / "admin")

            with mock.patch.object(
                NzbObject,
                "admin_path",
                new_callable=mock.PropertyMock,
            ) as admin_path_mock:
                admin_path_mock.return_value = admin_path
                self.nzo.download_path = str(tmp_path / "download")
                os.mkdir(self.nzo.download_path)
                os.mkdir(self.nzo.admin_path)

                # NzbFile requires some constructor args; use dummy but valid values
                self.nzf = NzbFile(
                    date=self.nzo.avg_date,
                    subject="test-file",
                    raw_article_db=[[None, None]],
                    file_bytes=0,
                    nzo=self.nzo,
                )
                self.nzo.files.append(self.nzf)
                self.nzf.type = "yenc"  # for writes from article cache
                assert self.nzf.prepare_filepath() is not None
                # Clear the state after prepare_filepath
                self.nzf.articles.clear()
                self.nzf.decodetable.clear()

                with mock.patch.object(Assembler, "write", wraps=Assembler.write) as mocked_assembler_write:
                    yield mocked_assembler_write

                # All articles should be marked on_disk, unless they were lost
                for article in self.nzf.decodetable:
                    assert article.on_disk is True or article.failed

                # File should be marked assembled
                assert self.nzf.assembled is True
        finally:
            # Reset values after test
            del sabnzbd.Downloader
            del sabnzbd.ArticleCache
            del sabnzbd.Assembler

    def _make_article(
        self, nzf: NzbFile, offset: int, data: bytearray, decoded: bool = True, can_direct_write: bool = True
    ) -> tuple[Article, bytearray]:
        article = Article("msgid", len(data), nzf)
        article.decoded = decoded
        article.data_begin = offset
        article.data_size = len(data) if can_direct_write else None
        article.decoded_size = len(data)
        article.crc32 = crc32(data)
        article.tries = 1  # force aborts if never tried
        return article, data

    def _make_request(
        self,
        nzf: NzbFile,
        articles: list[tuple[Article, bytearray]],
    ):
        article_data = {}
        for article, raw in articles:
            nzf.decodetable.append(article)
            article_data[article] = raw
        expected = b"".join(article_data.values())
        nzf.bytes = len(expected)
        sabnzbd.ArticleCache.load_article = mock.Mock(side_effect=lambda article: article_data.get(article))

        nzf.file_size = nzf.bytes

        return article_data.values(), expected

    @staticmethod
    def _assert_expected_content(nzf: NzbFile, expected: bytes):
        with open(nzf.filepath, "rb") as f:
            content = f.read()
        assert content == expected
        assert nzf.assembler_next_index == len(nzf.decodetable)
        assert nzf.contiguous_offset() == nzf.file_size
        # crc32 is finalized in post-processing, not during assembly. Once combined in decodetable
        # order it must match the file regardless of the order articles were written to disk
        nzf.finalize_crc32()
        assert nzf.crc32 == crc32(expected)

    def test_assemble_direct_write(self, assembler):
        """Pure direct write mode"""
        _data, expected = self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello"), can_direct_write=True),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world"), can_direct_write=True),
            ],
        )
        assert self.nzf.contiguous_offset() == 0
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=True)
        self._assert_expected_content(self.nzf, expected)

    def test_assemble_direct_write_aborted_to_append(self, assembler):
        """
        Start in direct_write, but encounter an article that cannot be direct-written.
        Assembler should abort direct_write and switch to append mode.
        """
        _data, expected = self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello"), can_direct_write=True),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world"), can_direct_write=False),
                self._make_article(self.nzf, offset=10, data=bytearray(b"12345"), can_direct_write=True),
            ],
        )
        # [0] direct_write, [1] append, [2] append
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=True)
        self._assert_expected_content(self.nzf, expected)

    def test_assemble_direct_append_direct_append(self, assembler):
        """Out-of-order direct write via cache, append fills the gap."""
        _data, expected = self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello"), can_direct_write=True),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world"), can_direct_write=False),
                self._make_article(
                    self.nzf, offset=10, data=bytearray(b"12345"), decoded=False, can_direct_write=False
                ),
                self._make_article(
                    self.nzf, offset=15, data=bytearray(b"abcde"), decoded=False, can_direct_write=True
                ),  # Cache direct
            ],
        )
        # [0] direct_write, [1] append
        Assembler.assemble(self.nzo, self.nzf, file_done=False, allow_non_contiguous=False, direct_write=True)
        assert assembler.call_count == 2
        assert self.nzf.contiguous_offset() == 10
        # [3] direct_write
        article = self.nzf.decodetable[3]
        article.decoded = True
        Assembler.assemble_article(article, sabnzbd.ArticleCache.load_article(article))
        assert assembler.call_count == 3
        assert self.nzf.contiguous_offset() == 10  # was not a sequential write
        # [3] append
        article = self.nzf.decodetable[2]
        article.decoded = True
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=True)
        assert assembler.call_count == 4
        self._assert_expected_content(self.nzf, expected)

    def test_assemble_direct_write_aborted_to_append_second_attempt(self, assembler):
        """Second attempt after initial partial assemble, including revert to append mode."""
        _data, expected = self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello"), can_direct_write=True),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world"), can_direct_write=False),
                self._make_article(
                    self.nzf, offset=10, data=bytearray(b"12345"), decoded=False, can_direct_write=False
                ),
            ],
        )
        # [0] direct_write, [1] append
        Assembler.assemble(self.nzo, self.nzf, file_done=False, allow_non_contiguous=False, direct_write=True)
        assert self.nzf.decodetable[2].on_disk is False
        self.nzf.decodetable[2].decoded = True
        # [2] append
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=True)
        self._assert_expected_content(self.nzf, expected)

    def test_assemble_append_direct_second_attempt(self, assembler):
        """Second attempt after initial partial assemble"""
        _data, expected = self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello"), can_direct_write=False),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world"), decoded=False, can_direct_write=True),
            ],
        )
        # [0] append
        Assembler.assemble(self.nzo, self.nzf, file_done=False, allow_non_contiguous=False, direct_write=False)
        self.nzf.decodetable[1].decoded = True
        # [1] append
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=True)
        self._assert_expected_content(self.nzf, expected)

    def test_assemble_append_only(self, assembler):
        """Pure append mode"""
        _data, expected = self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"abcd"), can_direct_write=False),
                self._make_article(self.nzf, offset=0, data=bytearray(b"efg"), can_direct_write=False),
            ],
        )
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=False)
        self._assert_expected_content(self.nzf, expected)

    def test_assemble_append_second_attempt(self, assembler):
        """Pure append mode, second attempt"""
        _data, expected = self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"abcd"), can_direct_write=False),
                self._make_article(self.nzf, offset=0, data=bytearray(b"efg"), decoded=False, can_direct_write=False),
            ],
        )
        # [0] append
        Assembler.assemble(self.nzo, self.nzf, file_done=False, allow_non_contiguous=False, direct_write=False)
        assert self.nzf.assembled is False
        self.nzf.decodetable[1].decoded = True
        # [1] append
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=False)
        self._assert_expected_content(self.nzf, expected)

    def test_assemble_append_first_not_decoded(self, assembler):
        """Pure append mode, second attempt"""
        _data, expected = self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"abcd"), decoded=False, can_direct_write=False),
                self._make_article(self.nzf, offset=0, data=bytearray(b"efg"), can_direct_write=False),
            ],
        )
        # Nothing written
        Assembler.assemble(self.nzo, self.nzf, file_done=False, allow_non_contiguous=False, direct_write=False)
        assert not os.path.exists(self.nzf.filepath)
        self.nzf.decodetable[0].decoded = True
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=False)
        self._assert_expected_content(self.nzf, expected)

    def test_append_leaves_a_lost_article_as_a_gap(self, assembler):
        """Sequential writes still put each article at its own offset"""
        self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello")),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world"), decoded=False),
                self._make_article(self.nzf, offset=10, data=bytearray(b"12345")),
            ],
        )
        self.nzf.decodetable[1].failed = True
        self.nzf.decodetable[1].crc32 = None
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=False)
        with open(self.nzf.filepath, "rb") as f:
            assert f.read() == b"hello" + bytes(5) + b"12345"
        assert self.nzf.direct_written

    def test_an_article_whose_data_was_lost_fails(self, assembler):
        """A decoded article that has no data left cannot vouch for the file in the quick check"""
        self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello")),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world")),
                self._make_article(self.nzf, offset=10, data=bytearray(b"12345")),
            ],
        )
        lost = self.nzf.decodetable[1]
        load_article = sabnzbd.ArticleCache.load_article
        sabnzbd.ArticleCache.load_article = mock.Mock(
            side_effect=lambda article: None if article is lost else load_article(article)
        )
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=True)
        with open(self.nzf.filepath, "rb") as f:
            assert f.read() == b"hello" + bytes(5) + b"12345"
        assert lost.failed
        self.nzf.finalize_crc32()
        assert self.nzf.crc32 is None

    def test_append_extends_a_file_whose_last_article_was_lost(self, assembler):
        self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello")),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world"), decoded=False),
            ],
        )
        Assembler.assemble(self.nzo, self.nzf, file_done=False, allow_non_contiguous=False, direct_write=False)
        self.nzf.decodetable[1].failed = True
        self.nzf.decodetable[1].crc32 = None
        with mock.patch.object(sabnzbd.cfg.direct_write, "get", return_value=True):
            Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=False)
        with open(self.nzf.filepath, "rb") as f:
            assert f.read() == b"hello" + bytes(5)

    def test_append_leaves_a_file_whose_last_article_was_lost_short_without_direct_write(self, assembler):
        self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello")),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world"), decoded=False),
            ],
        )
        Assembler.assemble(self.nzo, self.nzf, file_done=False, allow_non_contiguous=False, direct_write=False)
        self.nzf.decodetable[1].failed = True
        self.nzf.decodetable[1].crc32 = None
        with mock.patch.object(sabnzbd.cfg.direct_write, "get", return_value=False):
            Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=False)
        with open(self.nzf.filepath, "rb") as f:
            assert f.read() == b"hello"

    @pytest.fixture
    def streaming(self):
        with (
            mock.patch.object(sabnzbd.cfg.direct_decode, "get", return_value=True),
            mock.patch.object(sabnzbd.cfg.direct_write, "get", return_value=True),
            mock.patch.object(sabnzbd, "WriteMonitor", SimpleNamespace(allow_direct_decode=True), create=True),
        ):
            yield

    def test_stream_before_first_article_preallocates(self, assembler, streaming):
        _data, expected = self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello")),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world")),
            ],
        )
        writer = NewsWrapper.article_sink(None, self.nzf.decodetable[1])
        assert writer is not None
        assert self.nzf.preallocated
        assert writer.size == len(expected)
        writer.write(b"world", 5)
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=True)
        self._assert_expected_content(self.nzf, expected)

    @pytest.mark.parametrize("file_type, streams", [(None, True), ("yenc", True), ("uu", False)])
    def test_stream_first_article(self, assembler, streaming, file_type, streams):
        _data, expected = self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello")),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world")),
            ],
        )
        first = self.nzf.decodetable[0]
        first.lowest_partnum = True
        self.nzf.type = file_type
        writer = NewsWrapper.article_sink(None, first)
        assert (writer is not None) is streams
        if writer:
            writer.write(b"hello", 0)
        self.nzf.type = file_type or "yenc"
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=True)
        with open(self.nzf.filepath, "rb") as f:
            assert f.read() == expected

    def test_a_finished_file_is_flushed_before_it_is_assembled(self, assembler):
        self._make_request(self.nzf, [self._make_article(self.nzf, offset=0, data=bytearray(b"hello"))])
        assembled_at_flush = []
        with mock.patch.object(
            sabnzbd.Assembler, "flush_writer", side_effect=lambda nzf: assembled_at_flush.append(nzf.assembled)
        ):
            Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=True)
        assert assembled_at_flush == [False]
        assert self.nzf.assembled

    def test_precheck_does_not_stream(self, assembler, streaming):
        self._make_request(self.nzf, [self._make_article(self.nzf, offset=0, data=bytearray(b"hello"))])
        self.nzo.precheck = True
        with mock.patch.object(NzbFile, "prepare_filepath") as prepare_filepath:
            assert NewsWrapper.article_sink(None, self.nzf.decodetable[0]) is None
        prepare_filepath.assert_not_called()
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=True)

    def test_stream_before_file_size_is_known(self, assembler, streaming):
        _data, expected = self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello")),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world")),
            ],
        )
        self.nzf.file_size = None
        writer = NewsWrapper.article_sink(None, self.nzf.decodetable[1])
        assert writer is not None
        assert not self.nzf.preallocated
        writer.write(b"world", 5)
        self.nzf.file_size = len(expected)
        assert NewsWrapper.article_sink(None, self.nzf.decodetable[0]) is writer
        assert self.nzf.preallocated
        writer.write(b"hello", 0)
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=True)
        self._assert_expected_content(self.nzf, expected)

    def test_finished_file_already_sized_is_not_reopened(self, assembler):
        self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello")),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world")),
            ],
        )
        self.nzf.file_size = 10
        Assembler.assemble(self.nzo, self.nzf, file_done=False, allow_non_contiguous=False, direct_write=True)
        assert self.nzf.preallocated
        sabnzbd.Assembler.close_writer(self.nzf)
        with mock.patch.object(sabnzbd.Assembler, "get_writer") as get_writer:
            Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=True)
        get_writer.assert_not_called()

    def test_direct_write_allocates_the_size_par2_records(self, assembler):
        self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello")),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world")),
            ],
        )
        # The yEnc headers overstate the size, which par2 records correctly
        self.nzf.file_size = 16
        self.nzo.par2packs = {"set": {self.nzf.filename: FilePar2Info(self.nzf.filename, b"", 10)}}
        self.nzf.apply_par2_file_size()
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=True)
        with open(self.nzf.filepath, "rb") as f:
            assert f.read() == b"helloworld"

    @pytest.mark.parametrize("par2_size", [None, 8])
    def test_an_article_past_the_end_of_the_file_is_not_written(self, assembler, par2_size):
        self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello")),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world")),
            ],
        )
        if par2_size:
            # As when a par2 set arrives: its size replaces the one from the yEnc headers
            self.nzo.par2packs = {"set": {self.nzf.filename: FilePar2Info(self.nzf.filename, b"", par2_size)}}
            self.nzf.apply_par2_file_size()
        else:
            self.nzf.file_size = 8
        assert self.nzf.decodetable[0].can_direct_write
        assert not self.nzf.decodetable[1].can_direct_write
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=True)
        # Its offsets are wrong, so it is lost for par2 to repair, and the file keeps its size
        with open(self.nzf.filepath, "rb") as f:
            assert f.read() == b"hello\x00\x00\x00"
        assert not self.nzf.decodetable[0].failed and self.nzf.decodetable[0].crc32 is not None
        assert self.nzf.decodetable[1].failed and self.nzf.decodetable[1].crc32 is None

    @pytest.mark.parametrize("direct_write", [True, False])
    def test_append_with_par2_size_and_unknown_article_size(self, assembler, direct_write):
        _data, expected = self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"abcd"), can_direct_write=False),
                self._make_article(self.nzf, offset=0, data=bytearray(b"efg"), can_direct_write=False),
            ],
        )
        self.nzf.file_size = None
        with mock.patch.object(sabnzbd.cfg.direct_write, "get", return_value=True):
            Assembler.assemble(
                self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=direct_write
            )
        with open(self.nzf.filepath, "rb") as f:
            assert f.read() == expected

    def test_append_without_offsets_packs_at_a_running_offset(self, assembler):
        _data, expected = self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"abcd"), can_direct_write=False),
                self._make_article(self.nzf, offset=0, data=bytearray(b"efg"), can_direct_write=False),
            ],
        )
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=False)
        self._assert_expected_content(self.nzf, expected)
        assert not self.nzf.direct_written

    def test_append_after_reopen_continues_past_a_failed_article(self, assembler):
        """A failed article that was never written takes no room when the append offset is recomputed"""
        self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello"), can_direct_write=False),
                self._make_article(self.nzf, offset=0, data=bytearray(b"world"), can_direct_write=False),
                self._make_article(self.nzf, offset=0, data=bytearray(b"123"), can_direct_write=False),
                self._make_article(self.nzf, offset=0, data=bytearray(b"xyz"), can_direct_write=False, decoded=False),
            ],
        )
        self.nzf.type = "uu"
        self.nzf.file_size = None
        failed = self.nzf.decodetable[1]
        failed.decoded, failed.failed, failed.decoded_size, failed.crc32 = False, True, None, None
        Assembler.assemble(self.nzo, self.nzf, file_done=False, allow_non_contiguous=False, direct_write=False)

        # The handle is closed in between, so the append offset comes from contiguous_offset
        sabnzbd.Assembler.close_writer(self.nzf)
        self.nzf.decodetable[3].decoded = True
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=False)
        with open(self.nzf.filepath, "rb") as f:
            assert f.read() == b"hello123xyz"

    def test_append_does_not_count_a_failed_article_that_was_decoded(self, assembler):
        """A decoded article that failed later, such as with its cached data lost, takes no room either"""
        self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello"), can_direct_write=False),
                self._make_article(self.nzf, offset=0, data=bytearray(b"world"), can_direct_write=False),
                self._make_article(self.nzf, offset=0, data=bytearray(b"123"), can_direct_write=False),
                self._make_article(self.nzf, offset=0, data=bytearray(b"xyz"), can_direct_write=False, decoded=False),
            ],
        )
        self.nzf.type = "uu"
        self.nzf.file_size = None
        failed = self.nzf.decodetable[1]
        failed.failed, failed.crc32 = True, None
        assert failed.decoded_size == 5
        Assembler.assemble(self.nzo, self.nzf, file_done=False, allow_non_contiguous=False, direct_write=False)

        # The handle is closed in between, so the append offset comes from contiguous_offset
        sabnzbd.Assembler.close_writer(self.nzf)
        self.nzf.decodetable[3].decoded = True
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=False)
        with open(self.nzf.filepath, "rb") as f:
            assert f.read() == b"hello123xyz"

    def test_force_append(self, assembler):
        """Force in direct_write mode, then fill in gaps in append mode"""
        _data, expected = self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello")),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world"), decoded=False, can_direct_write=False),
                self._make_article(self.nzf, offset=10, data=bytearray(b"12345")),
                self._make_article(self.nzf, offset=15, data=bytearray(b"abcd"), decoded=False, can_direct_write=False),
                self._make_article(self.nzf, offset=19, data=bytearray(b"efg")),
            ],
        )
        # [0] direct, [2] direct, [4], direct
        Assembler.assemble(self.nzo, self.nzf, file_done=False, allow_non_contiguous=True, direct_write=True)
        assert assembler.call_count == 3
        assert self.nzf.assembled is False
        # [1] append, [3], append
        self.nzf.decodetable[1].decoded = True
        self.nzf.decodetable[3].decoded = True
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=False)
        assert assembler.call_count == 5
        self._assert_expected_content(self.nzf, expected)

    def test_force_force_direct(self, assembler):
        """Force the first, then force the last, then direct the gap"""
        _data, expected = self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello")),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world"), decoded=False),
                self._make_article(self.nzf, offset=10, data=bytearray(b"12345"), decoded=False),
            ],
        )
        # [0] direct
        Assembler.assemble(self.nzo, self.nzf, file_done=False, allow_non_contiguous=False, direct_write=True)
        assert assembler.call_count == 1
        assert self.nzf.assembler_next_index == 1
        # Client restart
        self.nzf.assembler_next_index = 0
        # force: [2] direct
        self.nzf.decodetable[2].decoded = True
        Assembler.assemble(self.nzo, self.nzf, file_done=False, allow_non_contiguous=True, direct_write=True)
        assert assembler.call_count == 2
        assert self.nzf.assembler_next_index == 1
        # [1] direct
        self.nzf.decodetable[1].decoded = True
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=True)
        assert assembler.call_count == 3
        self._assert_expected_content(self.nzf, expected)

    def test_crc32_correct_when_gap_filled_out_of_order(self, assembler):
        """Pausing flushes the cache non-contiguously, so later articles are written before an earlier gap article.
        The finalized crc32 must still match the file, which is combined in decodetable order."""
        _data, expected = self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello")),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world"), decoded=False),
                self._make_article(self.nzf, offset=10, data=bytearray(b"12345")),
            ],
        )
        # Forced flush writes [0] and [2], skipping the not-yet-decoded gap [1]
        Assembler.assemble(self.nzo, self.nzf, file_done=False, allow_non_contiguous=True, direct_write=True)
        assert self.nzf.crc32 is None  # not finalized until file_done
        # Gap article arrives last and the file completes
        self.nzf.decodetable[1].decoded = True
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=True)
        self._assert_expected_content(self.nzf, expected)

    def test_finalize_crc32_none_when_article_missing(self, assembler):
        """A file with a missing article crc cannot be verified, so crc32 is None."""
        _data, expected = self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello")),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world")),
            ],
        )
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=True)
        self._assert_expected_content(self.nzf, expected)
        # A missing per-article crc (e.g. article never decoded) makes the whole-file crc unverifiable
        self.nzf.decodetable[1].crc32 = None
        self.nzf.finalize_crc32()
        assert self.nzf.crc32 is None


class TestDiskspaceCheck:
    """Tests for Assembler.diskspace_check"""

    @pytest.fixture(autouse=True)
    def setup_mocks(self):
        self.nzo = make_mock_nzo(bytes=int(2 * GIGI), unpack=True)

        self.nzf = mock.Mock()
        self.nzf.bytes = int(0.5 * GIGI)

        self.mock_downloader = mock.Mock()
        self.mock_scheduler = mock.Mock()
        self.mock_notifier = mock.Mock()
        self.mock_emailer = mock.Mock()

        try:
            sabnzbd.Downloader = self.mock_downloader
            sabnzbd.Scheduler = self.mock_scheduler

            with (
                mock.patch.object(sabnzbd, "notifier", self.mock_notifier),
                mock.patch.object(sabnzbd, "emailer", self.mock_emailer),
                mock.patch("sabnzbd.assembler.diskspace_single") as self.mock_diskspace,
                mock.patch("sabnzbd.assembler.get_complete_directory") as self.mock_get_complete_dir,
                mock.patch("sabnzbd.assembler.same_device", return_value=False) as self.mock_same_device,
                mock.patch("sabnzbd.assembler.cfg") as self.mock_cfg,
            ):
                # Defaults: plenty of space, no direct_unpack, autoresume on, separate devices
                self.mock_get_complete_dir.return_value = ("/complete", None, True)
                self.mock_cfg.download_free.get_float.return_value = 1 * GIGI
                self.mock_cfg.complete_free.get_float.return_value = 2 * GIGI
                self.mock_cfg.direct_unpack.return_value = False
                self.mock_cfg.fulldisk_autoresume.return_value = True
                self.mock_cfg.download_dir.get_path.return_value = "/download"
                yield
        finally:
            del sabnzbd.Downloader
            del sabnzbd.Scheduler

    def _set_diskspace(self, download_free_gb: float, complete_free_gb: float, complete_path: str = "/complete"):
        spaces = {
            "/download": Diskspace(path="/download", free=download_free_gb),
            complete_path: Diskspace(path=complete_path, free=complete_free_gb),
        }
        self.mock_diskspace.side_effect = lambda path: spaces[path]

    def test_download_dir_full(self):
        """Pause when download_dir has insufficient space"""
        # download_free=1GiB, nzf.bytes=0.5GiB => required = 1.5 GiB, free = 1.0 GiB
        self._set_diskspace(download_free_gb=1.0, complete_free_gb=50.0)
        Assembler.diskspace_check(self.nzo, self.nzf)

        expected_required = (1 * GIGI + self.nzf.bytes) / GIGI
        self.mock_downloader.pause.assert_called_once()
        self.mock_scheduler.plan_diskspace_resume.assert_called_once_with("/download", expected_required)

    def test_complete_dir_full_direct_unpack(self):
        """Pause when complete_dir is full during direct_unpack"""
        self._set_diskspace(download_free_gb=50.0, complete_free_gb=1.0)
        self.mock_cfg.direct_unpack.return_value = True

        Assembler.diskspace_check(self.nzo, self.nzf)

        expected_required = (2 * GIGI) / GIGI
        self.mock_downloader.pause.assert_called_once()
        self.mock_scheduler.plan_diskspace_resume.assert_called_once_with("/complete", expected_required)

    def test_complete_dir_full_near_completion(self):
        """Pause when complete_dir is full and download is >90% done"""
        self.nzo.bytes_tried = int(self.nzo.bytes * 0.96)
        self.nzo.bytes_par2 = 0
        self._set_diskspace(download_free_gb=50.0, complete_free_gb=1.0)

        Assembler.diskspace_check(self.nzo, self.nzf)

        expected_required = (2 * GIGI + self.nzo.bytes) / GIGI  # (complete_free + nzo.bytes)
        self.mock_downloader.pause.assert_called_once()
        self.mock_scheduler.plan_diskspace_resume.assert_called_once_with("/complete", expected_required)

    def test_complete_dir_no_check_below_90_percent(self):
        """No complete_dir check when download is below 90% and not direct_unpack"""
        self.nzo.bytes_tried = int(self.nzo.bytes * 0.50)
        self._set_diskspace(download_free_gb=50.0, complete_free_gb=0.1)

        Assembler.diskspace_check(self.nzo, self.nzf)

        self.mock_downloader.pause.assert_not_called()
        self.mock_scheduler.plan_diskspace_resume.assert_not_called()
        # complete_dir is not asked below 90%
        self.mock_diskspace.assert_called_once_with("/download")

    def test_complete_dir_asked_near_completion(self):
        """The complete_dir is asked once the download is >90% done"""
        self.nzo.bytes_tried = int(self.nzo.bytes * 0.96)
        self.nzo.bytes_par2 = 0
        self._set_diskspace(download_free_gb=50.0, complete_free_gb=50.0)

        Assembler.diskspace_check(self.nzo, self.nzf)

        self.mock_diskspace.assert_any_call("/complete")
        self.mock_downloader.pause.assert_not_called()

    def test_complete_dir_custom_path(self):
        """full_dir is the actual path when complete_dir differs from default"""
        custom_path = "/custom/complete"
        self.mock_get_complete_dir.return_value = (custom_path, None, True)
        self._set_diskspace(download_free_gb=50.0, complete_free_gb=1.0, complete_path=custom_path)
        self.mock_cfg.direct_unpack.return_value = True

        Assembler.diskspace_check(self.nzo, self.nzf)

        self.mock_downloader.pause.assert_called_once()
        self.mock_scheduler.plan_diskspace_resume.assert_called_once_with(custom_path, mock.ANY)

    def test_enough_space(self):
        """No action when both dirs have sufficient space"""
        self._set_diskspace(download_free_gb=50.0, complete_free_gb=50.0)

        Assembler.diskspace_check(self.nzo, self.nzf)

        self.mock_downloader.pause.assert_not_called()
        self.mock_scheduler.plan_diskspace_resume.assert_not_called()
        self.mock_notifier.send_notification.assert_not_called()
        self.mock_emailer.diskfull_mail.assert_not_called()

    def test_autoresume_disabled(self):
        """plan_diskspace_resume not called when fulldisk_autoresume is off"""
        self._set_diskspace(download_free_gb=1.0, complete_free_gb=50.0)
        self.mock_cfg.fulldisk_autoresume.return_value = False

        Assembler.diskspace_check(self.nzo, self.nzf)

        self.mock_downloader.pause.assert_called_once()
        self.mock_scheduler.plan_diskspace_resume.assert_not_called()

    def test_download_dir_full_notifications(self):
        """Verify notifications and email are sent on disk full"""
        self._set_diskspace(download_free_gb=1.0, complete_free_gb=50.0)

        Assembler.diskspace_check(self.nzo, self.nzf)

        self.mock_notifier.send_notification.assert_called_once()
        self.mock_emailer.diskfull_mail.assert_called_once()


class DiskspaceCheckResult(NamedTuple):
    paused: bool
    full_dir: Optional[str]
    required_space: Optional[float]


class TestDiskspaceCheckScenarios:
    """Assembler.diskspace_check across post-processing options and single/multi-device layouts."""

    @pytest.fixture(autouse=True)
    def setup_mocks(self):
        self.mock_downloader = mock.Mock()
        self.mock_scheduler = mock.Mock()

        try:
            sabnzbd.Downloader = self.mock_downloader
            sabnzbd.Scheduler = self.mock_scheduler

            with (
                mock.patch.object(sabnzbd, "notifier"),
                mock.patch.object(sabnzbd, "emailer"),
                mock.patch("sabnzbd.assembler.diskspace_single") as self.mock_diskspace,
                mock.patch("sabnzbd.assembler.get_complete_directory") as self.mock_get_complete_dir,
                mock.patch("sabnzbd.assembler.same_device") as self.mock_same_device,
                mock.patch("sabnzbd.assembler.cfg") as self.mock_cfg,
            ):
                self.mock_get_complete_dir.return_value = ("/complete", None, True)
                self.mock_cfg.fulldisk_autoresume.return_value = True
                self.mock_cfg.download_dir.get_path.return_value = "/download"
                yield
        finally:
            del sabnzbd.Downloader
            del sabnzbd.Scheduler

    def _run_check(
        self,
        job_gb: float,
        progress: float,
        pp: int,
        same_device: bool,
        disk_free_gb: float = 120.0,
        complete_disk_free_gb: Optional[float] = None,
        complete_free_gb: float = 5.0,
        download_free_gb: float = 1.0,
        par2_gb: float = 0.0,
        direct_unpack: bool = False,
        file_gb: float = 0.05,
    ) -> DiskspaceCheckResult:
        """Run one check against a modeled disk layout.

        disk_free_gb is the free space on the download device *before* the job started; the bytes
        downloaded so far are subtracted from it. On a single-device layout the complete dir sees
        that same reduced figure, because the partially downloaded job is already occupying it."""
        nzo = make_mock_nzo(bytes=int(job_gb * GIGI), bytes_par2=int(par2_gb * GIGI))
        nzo.bytes_tried = int((nzo.bytes - nzo.bytes_par2) * progress)
        nzo.repair, nzo.unpack, nzo.delete = pp_to_opts(pp)

        nzf = mock.Mock()
        nzf.bytes = int(file_gb * GIGI)

        download_dir_free = disk_free_gb - nzo.bytes_tried / GIGI
        if same_device:
            complete_dir_free = download_dir_free
        else:
            complete_dir_free = disk_free_gb if complete_disk_free_gb is None else complete_disk_free_gb

        self.spaces = {
            "/download": Diskspace(path="/download", free=download_dir_free),
            "/complete": Diskspace(path="/download" if same_device else "/complete", free=complete_dir_free),
        }
        self.mock_diskspace.side_effect = lambda path: self.spaces[path]
        self.mock_same_device.return_value = same_device
        self.mock_cfg.download_free.get_float.return_value = download_free_gb * GIGI
        self.mock_cfg.complete_free.get_float.return_value = complete_free_gb * GIGI
        self.mock_cfg.direct_unpack.return_value = direct_unpack

        Assembler.diskspace_check(nzo, nzf)

        paused = self.mock_downloader.pause.called
        resume_call = self.mock_scheduler.plan_diskspace_resume.call_args
        return DiskspaceCheckResult(
            paused=paused,
            full_dir=resume_call.args[0] if resume_call else None,
            required_space=resume_call.args[1] if resume_call else None,
        )

    @pytest.mark.parametrize("pp", [0, 1, 2, 3])
    @pytest.mark.parametrize("same_device", [True, False])
    def test_job_size_required_only_when_unpacking_or_crossing_devices(self, pp, same_device):
        """Room for the whole job is needed when it gets unpacked (pp 2 and 3) or when the move to
        complete_dir crosses devices. A Download-only or Repair-only job on one device does not."""
        result = self._run_check(
            job_gb=61.0,
            progress=0.95,
            pp=pp,
            same_device=same_device,
            disk_free_gb=118.0,
            complete_disk_free_gb=60.0,
        )

        if pp >= 2 or not same_device:
            assert result.paused is True
            assert result.required_space == pytest.approx(5.0 + 61.0)
        else:
            assert result.paused is False

    def test_reported_issue_scenario(self):
        """#3531: 61GB job, 118GB free at the start, 5GB complete_free and all unpacking off.
        Used to pause at ~90% because the bytes already downloaded were deducted from
        complete_dir.free while the requirement still asked for the whole job on top of them."""
        result = self._run_check(job_gb=61.0, progress=0.91, pp=0, same_device=True, disk_free_gb=118.0)

        assert result.paused is False
        # Free space is below the old requirement, but well above the reserve it now has to meet
        assert 5.0 < self.spaces["/complete"].free < 5.0 + 61.0

    @pytest.mark.parametrize(
        "scenario, expect_full_dir, expect_required",
        [
            pytest.param(
                # Moving to another device really does copy the whole job, so it is still required
                {"job_gb": 61.0, "progress": 0.91, "pp": 0, "same_device": False, "complete_disk_free_gb": 60.0},
                "/complete",
                66.0,
                id="download_only_separate_devices",
            ),
            pytest.param(
                # Unpacking writes a second copy alongside the archives, also on one device
                {"job_gb": 61.0, "progress": 0.95, "pp": 2, "same_device": True, "disk_free_gb": 118.0},
                "/download",
                66.0,
                id="unpack_single_device",
            ),
            pytest.param(
                {"job_gb": 40.0, "progress": 1.0, "pp": 0, "same_device": True, "disk_free_gb": 80.0},
                None,
                None,
                id="download_only_single_device_fully_downloaded",
            ),
            pytest.param(
                {"job_gb": 61.0, "progress": 0.99, "pp": 2, "same_device": False, "complete_disk_free_gb": 70.0},
                None,
                None,
                id="separate_device_complete_dir_large_enough",
            ),
            pytest.param(
                # 40GB of articles plus the 5GB threshold would fit in the 52GB available, but the
                # par2 blocks are counted too even though they are usually never downloaded
                {
                    "job_gb": 50.0,
                    "par2_gb": 10.0,
                    "progress": 0.95,
                    "pp": 1,
                    "same_device": False,
                    "complete_disk_free_gb": 52.0,
                },
                "/complete",
                55.0,
                id="par2_bytes_included_in_requirement",
            ),
            pytest.param(
                # cfg.direct_unpack is global, but DirectUnpacker also requires nzo.unpack, so a
                # pp=0 job never direct unpacks and must not take the direct_unpack branch
                {
                    "job_gb": 61.0,
                    "progress": 0.95,
                    "pp": 0,
                    "same_device": False,
                    "complete_disk_free_gb": 8.0,
                    "direct_unpack": True,
                },
                "/complete",
                66.0,
                id="direct_unpack_ignored_for_download_only_job",
            ),
            pytest.param(
                # A job that does direct unpack is checked against the reserve alone, from the
                # start of the download rather than at 90%
                {
                    "job_gb": 61.0,
                    "progress": 0.10,
                    "pp": 2,
                    "same_device": False,
                    "complete_disk_free_gb": 4.0,
                    "direct_unpack": True,
                },
                "/complete",
                5.0,
                id="direct_unpack_checks_reserve_only",
            ),
            pytest.param(
                # complete_free defaults to empty (0), but the check still applies because the job
                # size alone makes required_space non-zero
                {
                    "job_gb": 61.0,
                    "progress": 0.95,
                    "pp": 0,
                    "same_device": False,
                    "complete_free_gb": 0.0,
                    "complete_disk_free_gb": 60.0,
                },
                "/complete",
                61.0,
                id="complete_free_unset_separate_devices",
            ),
            pytest.param(
                # Nothing left to require, so the complete_dir check is skipped entirely
                {
                    "job_gb": 61.0,
                    "progress": 0.95,
                    "pp": 0,
                    "same_device": True,
                    "complete_free_gb": 0.0,
                    "disk_free_gb": 60.0,
                },
                None,
                None,
                id="complete_free_unset_single_device",
            ),
            pytest.param(
                # Both dirs are short: download_dir wins and the required_space handed to the
                # scheduler is the much smaller download_dir figure
                {
                    "job_gb": 61.0,
                    "progress": 0.95,
                    "pp": 2,
                    "same_device": False,
                    "disk_free_gb": 58.0,
                    "complete_disk_free_gb": 1.0,
                    "download_free_gb": 1.0,
                    "file_gb": 0.05,
                },
                "/download",
                1.05,
                id="download_dir_full_takes_precedence",
            ),
        ],
    )
    def test_diskspace_scenarios(self, scenario, expect_full_dir, expect_required):
        result = self._run_check(**scenario)

        assert result.paused is (expect_full_dir is not None)
        assert result.full_dir == expect_full_dir
        if expect_required is None:
            assert result.required_space is None
        else:
            assert result.required_space == pytest.approx(expect_required)


class TestWriterCache:
    """Handles are cached so an article does not cost an open and a close, which is the
    dominant syscall cost of a write at the rates this is built for. The risks are all
    about lifetime: a leaked handle, or one closed while a thread is still writing."""

    @pytest.fixture
    def assembler(self):
        try:
            sabnzbd.Assembler = Assembler()
            yield sabnzbd.Assembler
        finally:
            sabnzbd.Assembler.close_all_writers()
            del sabnzbd.Assembler

    @staticmethod
    def make_nzf(tmp_path, name):
        nzf = mock.Mock()
        nzf.nzf_id = name
        nzf.filepath = str(tmp_path / name)
        nzf.deleted = False
        nzf.nzo.removed_from_queue = False
        return nzf

    def test_the_same_handle_is_reused(self, assembler, tmp_path):
        nzf = self.make_nzf(tmp_path, "reused")
        first = assembler.get_writer(nzf)
        assert assembler.get_writer(nzf) is first

    def test_each_file_gets_its_own_handle(self, assembler, tmp_path):
        one = self.make_nzf(tmp_path, "one")
        two = self.make_nzf(tmp_path, "two")
        assert assembler.get_writer(one) is not assembler.get_writer(two)

    def test_close_writer_releases_it(self, assembler, tmp_path):
        nzf = self.make_nzf(tmp_path, "closed")
        writer = assembler.get_writer(nzf)
        assembler.close_writer(nzf)
        assert writer.closed is True
        assert nzf.nzf_id not in assembler.writers

    def test_close_writer_keeps_the_handle_until_its_writes_land(self, assembler, tmp_path):
        nzf = self.make_nzf(tmp_path, "closing")
        writer = mock.Mock()
        assembler.writers[nzf.nzf_id] = writer
        reopened = []
        writer.close.side_effect = lambda: reopened.append(assembler.get_writer(nzf))

        assembler.close_writer(nzf)

        assert reopened == [writer]
        assert nzf.nzf_id not in assembler.writers

    def test_close_all_writers_keeps_the_handles_until_their_writes_land(self, assembler, tmp_path):
        nzf = self.make_nzf(tmp_path, "shutdown")
        writer = mock.Mock()
        assembler.writers[nzf.nzf_id] = writer
        reopened = []
        writer.close.side_effect = lambda: reopened.append(assembler.get_writer(nzf))

        assembler.close_all_writers()

        assert reopened == [writer]
        assert not assembler.writers

    def test_a_collected_handle_lets_its_file_go(self, assembler, tmp_path):
        nzf = self.make_nzf(tmp_path, "collected")
        writer = assembler.get_writer(nzf)
        nzf_ref = weakref.ref(nzf)
        assembler.recent_writers.clear()
        del writer, nzf
        gc.collect()

        assert nzf_ref() is None

    def test_close_writer_is_safe_without_one(self, assembler, tmp_path):
        assembler.close_writer(self.make_nzf(tmp_path, "never_opened"))

    def test_a_finished_file_gives_its_handle_back(self, assembler, tmp_path):
        """clear_ready_bytes runs as a file completes, just before post-processing
        reads, renames or deletes it"""
        nzf = self.make_nzf(tmp_path, "finished")
        writer = assembler.get_writer(nzf)
        assembler.clear_ready_bytes(nzf)
        assert writer.closed is True

    def test_the_cache_is_bounded(self, assembler, tmp_path):
        """Handles are shared with every socket the downloader holds, so the cache
        cannot be allowed to grow with the queue"""
        files = [self.make_nzf(tmp_path, "file%d" % index) for index in range(ASSEMBLER_MAX_IDLE_WRITERS + 10)]
        for nzf in files:
            assembler.get_writer(nzf)

        assert len(assembler.writers) == ASSEMBLER_MAX_IDLE_WRITERS
        # Oldest evicted, newest kept
        assert files[0].nzf_id not in assembler.writers
        assert files[-1].nzf_id in assembler.writers

    def test_eviction_drops_rather_than_closes(self, assembler, tmp_path):
        """A thread may be inside a write on the handle being evicted. Closing it would
        turn that write into an error; dropping the reference lets it close once the
        write returns."""
        victim = self.make_nzf(tmp_path, "victim")
        held = assembler.get_writer(victim)  # a caller still holding it, mid-write

        for index in range(ASSEMBLER_MAX_IDLE_WRITERS + 1):
            assembler.get_writer(self.make_nzf(tmp_path, "filler%d" % index))

        assert victim.nzf_id not in assembler.recent_writers, "should have been evicted"
        assert held.closed is False, "evicting must not close a handle in use"
        # And it still works for whoever is holding it
        assert held.write(b"still valid", 0) == 11

    def test_use_keeps_a_handle_from_being_evicted(self, assembler, tmp_path):
        """Least recently used, so a file being actively written is not the one dropped"""
        busy = self.make_nzf(tmp_path, "busy")
        assembler.get_writer(busy)

        for index in range(ASSEMBLER_MAX_IDLE_WRITERS - 1):
            assembler.get_writer(self.make_nzf(tmp_path, "other%d" % index))
            assembler.get_writer(busy)

        assembler.get_writer(self.make_nzf(tmp_path, "one_too_many"))
        assert busy.nzf_id in assembler.recent_writers

    def test_an_evicted_handle_still_streaming_is_reused(self, assembler, tmp_path):
        """A pipelined request keeps its handle until the response arrives, and the next
        request for the same file must not open it a second time"""
        victim = self.make_nzf(tmp_path, "victim")
        decoder = sabctools.Decoder(1024)
        decoder.expect(victim, assembler.get_writer(victim, stream=True))
        held = weakref.ref(assembler.get_writer(victim, stream=True))

        for index in range(ASSEMBLER_MAX_IDLE_WRITERS):
            assembler.get_writer(self.make_nzf(tmp_path, "filler%d" % index))
        assert victim.nzf_id not in assembler.recent_writers

        assert assembler.get_writer(victim, stream=True) is held()

    def test_close_writer_closes_an_evicted_handle_still_streaming(self, assembler, tmp_path):
        victim = self.make_nzf(tmp_path, "victim")
        held = assembler.get_writer(victim, stream=True)
        for index in range(ASSEMBLER_MAX_IDLE_WRITERS):
            assembler.get_writer(self.make_nzf(tmp_path, "filler%d" % index))

        assembler.close_writer(victim)
        assert held.closed is True

    @mock.patch("sabnzbd.assembler.ASSEMBLER_MAX_STREAM_WRITERS", ASSEMBLER_MAX_IDLE_WRITERS + 8)
    def test_a_stream_past_the_ceiling_falls_back_to_memory(self, assembler, tmp_path):
        decoder = sabctools.Decoder(1024)
        for index in range(ASSEMBLER_MAX_IDLE_WRITERS + 8):
            nzf = self.make_nzf(tmp_path, "pinned%d" % index)
            decoder.expect(nzf, assembler.get_writer(nzf, stream=True))

        assert assembler.get_writer(self.make_nzf(tmp_path, "one_more"), stream=True) is None
        # The assembler still gets one
        assert assembler.get_writer(self.make_nzf(tmp_path, "assembled")) is not None

    def open_failing_writer(self, assembler, tmp_path, name):
        """A handle whose streamed writes failed, opened for a file"""
        nzf = self.make_nzf(tmp_path, name)
        writer = mock.Mock()
        writer.flush.side_effect = OSError(errno.EIO, "Input/output error", nzf.filepath)
        writer.failed_ranges.return_value = [(150, 100)]
        with mock.patch("sabnzbd.assembler.sabctools.FileWriter", return_value=writer):
            assert assembler.get_writer(nzf) is writer
        return nzf, writer

    def test_drain_writers_marks_the_articles_of_failed_writes(self, assembler, tmp_path):
        failed, failed_writer = self.open_failing_writer(assembler, tmp_path, "failed")
        fine = self.make_nzf(tmp_path, "fine")
        fine_writer = assembler.get_writer(fine)

        assembler.drain_writers()

        failed.forget_failed_writes.assert_called_once_with([(150, 100)])
        assert not fine.forget_failed_writes.called
        assert not failed_writer.close.called and not fine_writer.closed

    @pytest.mark.parametrize("recorded_by", ["drain_writers", "flush_writer"])
    def test_a_handle_whose_writes_failed_is_replaced_once_they_are_recorded(self, assembler, tmp_path, recorded_by):
        nzf, writer = self.open_failing_writer(assembler, tmp_path, "failed")

        if recorded_by == "drain_writers":
            assembler.drain_writers()
        else:
            with pytest.raises(OSError):
                assembler.flush_writer(nzf)

        # Left open for a write another thread may still be making through it
        assert not writer.close.called
        assert assembler.get_writer(nzf) is not writer

    def test_closing_a_handle_records_its_failed_writes(self, assembler, tmp_path):
        nzf, writer = self.open_failing_writer(assembler, tmp_path, "failed")

        assembler.close_writer(nzf)

        nzf.forget_failed_writes.assert_called_once_with([(150, 100)])
        assert writer.close.called

    def test_a_failed_write_is_reported_once(self, assembler, tmp_path, caplog):
        nzf, _ = self.open_failing_writer(assembler, tmp_path, "failed")

        assembler.drain_writers()
        assembler.drain_writers()

        nzf.forget_failed_writes.assert_called_once_with([(150, 100)])
        assert sum("Disk error" in record.getMessage() for record in caplog.records) == 1

    def test_close_all_writers_marks_the_articles_of_failed_writes(self, assembler, tmp_path):
        nzf, writer = self.open_failing_writer(assembler, tmp_path, "failed")

        assembler.close_all_writers()

        nzf.forget_failed_writes.assert_called_once_with([(150, 100)])
        assert writer.close.called

    def test_close_all_writers_leaves_a_writer_to_drain_while_flushing_it(self, assembler, tmp_path):
        nzf, writer = self.open_failing_writer(assembler, tmp_path, "failed")
        registered = []
        writer.flush.side_effect = lambda: registered.append(nzf.nzf_id in assembler.writers)

        assembler.close_all_writers()

        assert registered == [True]
        assert not assembler.writers

    def test_close_all_writers(self, assembler, tmp_path):
        files = [self.make_nzf(tmp_path, "shutdown%d" % index) for index in range(5)]
        writers = [assembler.get_writer(nzf) for nzf in files]
        assembler.close_all_writers()

        assert not assembler.writers
        assert all(writer.closed for writer in writers)

    def test_concurrent_get_writer_returns_one_handle(self, assembler, tmp_path):
        """Receive threads and the assembler thread both reach for the same file"""
        nzf = self.make_nzf(tmp_path, "contended")
        seen = []
        barrier = threading.Barrier(8)

        def fetch():
            barrier.wait()
            seen.append(assembler.get_writer(nzf))

        threads = [threading.Thread(target=fetch) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert len({id(writer) for writer in seen}) == 1

    def test_postponed_par2_is_closed_before_post_processing(self, assembler, tmp_path):
        """A par2 volume moved to extrapars after its first article was written never finishes,
        and post-processing deletes it once the set verifies"""
        with (
            mock.patch.object(NzbObject, "admin_path", new_callable=mock.PropertyMock, return_value=str(tmp_path)),
            mock.patch.object(sabnzbd, "NzbQueue", create=True),
            mock.patch.object(sabnzbd, "PostProcessor", create=True) as postprocessor,
        ):
            nzo = NzbObject("test.nzb")
            nzo.download_path = str(tmp_path)
            nzo.repair = True
            for name in ("setname.mkv", "setname.vol00+01.par2"):
                nzf = NzbFile(date=nzo.avg_date, subject=name, raw_article_db=[], file_bytes=0, nzo=nzo)
                nzf.filepath = os.path.join(nzo.download_path, nzf.filename)
                nzo.add_nzf(nzf)
            data, volume = nzo.files
            writers = [assembler.get_writer(nzf) for nzf in (data, volume)]

            nzo.postpone_pars("setname")
            assert volume in nzo.extrapars["setname"]
            assert volume not in nzo.files

            closed_at_handover = []
            postprocessor.process.side_effect = lambda _: closed_at_handover.extend(w.closed for w in writers)
            assembler.process(nzo)
            assembler.stop()
            assembler.run()

        assert closed_at_handover == [True, True]

    @pytest.mark.parametrize("deleted, removed_from_queue", [(True, False), (False, True)])
    def test_a_stream_does_not_reopen_a_finished_file(self, assembler, tmp_path, deleted, removed_from_queue):
        nzf = self.make_nzf(tmp_path, "finished")
        nzf.deleted = deleted
        nzf.nzo.removed_from_queue = removed_from_queue

        assert assembler.get_writer(nzf, stream=True) is None
        assert not assembler.writers
        assert not os.path.exists(nzf.filepath)
        # The assembler still writes what is left of it
        assert assembler.get_writer(nzf) is not None

    @pytest.mark.parametrize("name", ["streamed.rar", "streamed.par2"])
    @pytest.mark.parametrize("flush_fails", [True, False])
    def test_a_file_whose_flush_failed_is_not_finished(self, assembler, tmp_path, name, flush_fails):
        nzf = self.make_nzf(tmp_path, name)
        open(nzf.filepath, "wb").close()
        nzf.prepare_filepath.return_value = nzf.filepath
        writer = mock.Mock()
        if flush_fails:
            writer.flush.side_effect = OSError(errno.EIO, "Input/output error", nzf.filepath)
        writer.failed_ranges.return_value = [(150, 100), (400, 50)]
        assembler.writers[nzf.nzf_id] = writer
        nzo = mock.MagicMock(pp_or_finished=False)

        with (
            mock.patch.object(Assembler, "assemble", side_effect=lambda nzo, nzf, *args: assembler.flush_writer(nzf)),
            mock.patch.object(Assembler, "check_encrypted_and_unwanted") as check_encrypted_and_unwanted,
            mock.patch.object(assembler, "diskspace_check"),
            mock.patch("sabnzbd.assembler.rars.is_rarfile", return_value=name.endswith(".rar")),
            mock.patch("sabnzbd.assembler.par2file.is_par2_file", return_value=name.endswith(".par2")),
            mock.patch.object(sabnzbd, "Downloader", create=True) as downloader,
        ):
            downloader.paused = False
            assembler.queue.put(AssemblerTask(nzo, nzf, True, False, True))
            assembler.stop()
            assembler.run()

        assert writer.close.called is not flush_fails
        assert downloader.pause.called is flush_fails
        assert nzf.forget_failed_writes.called is flush_fails
        assert nzf.remove_admin.called is not flush_fails
        assert nzo.add_to_direct_unpacker.called is (not flush_fails and name.endswith(".rar"))
        # The checks still run on what was written
        assert check_encrypted_and_unwanted.called is name.endswith(".rar")
        assert nzo.handle_par2.called is name.endswith(".par2")

    def test_a_deleted_job_gets_no_new_handle(self, assembler, tmp_path):
        nzf = self.make_nzf(tmp_path, "deleted")
        nzf.nzo.status = Status.DELETED

        with pytest.raises(FileNotFoundError):
            assembler.get_writer(nzf)
        assert not assembler.writers
        assert not os.path.exists(nzf.filepath)


PASSWORD = "75f8c9f91969b42eaaadc389739df9ed65e8970f9ad333a146e4f73e3875b69a"


class TestCheckEncryptedAndUnwanted:
    @pytest.fixture(autouse=True)
    def config(self):
        with (
            mock.patch("sabnzbd.assembler.cfg") as cfg,
            mock.patch("sabnzbd.assembler.has_unwanted_extension", side_effect=lambda name: name == "testfile.bin"),
        ):
            cfg.pause_on_pwrar.return_value = True
            cfg.unwanted_extensions.return_value = ["bin"]
            cfg.action_on_unwanted_extensions.return_value = 1
            yield cfg

    @pytest.mark.parametrize(
        "test_dir, passwords, expected_encrypted, expected_password",
        [
            ("basic_rar3", [], 0, None),
            ("basic_rar5", [], 0, None),
            ("basic_rar3_64", [], 1, None),
            ("basic_rar3_64", ["", "UNDETERMINED"], -1, "UNDETERMINED"),
            ("basic_rar4_64_header", ["WRONG_PASSWORD"], 1, None),
            ("basic_rar4_64_header", ["WRONG_PASSWORD", PASSWORD], -1, PASSWORD),
            ("basic_rar5_64", ["WRONG_PASSWORD"], 1, None),
            ("basic_rar5_64", ["WRONG_PASSWORD", PASSWORD], -1, PASSWORD),
            ("basic_rar5_64_header_blake2", ["WRONG_PASSWORD"], 1, None),
            ("basic_rar5_64_header_blake2", ["WRONG_PASSWORD", PASSWORD], -1, PASSWORD),
        ],
    )
    def test_passwords(self, test_dir, passwords, expected_encrypted, expected_password):
        nzo = make_mock_nzo(encrypted=0)
        with mock.patch("sabnzbd.assembler.get_all_passwords", return_value=passwords):
            encrypted, unwanted = check_encrypted_and_unwanted_files(
                nzo, os.path.join(SAB_DATA_DIR, test_dir, "testfile.rar")
            )

        assert encrypted == (expected_encrypted == 1)
        assert nzo.encrypted == expected_encrypted
        assert nzo.correct_password == expected_password
        if expected_encrypted == 1 and "header" in test_dir:
            assert unwanted is None
        else:
            assert unwanted == "testfile.bin"

    def test_unwanted_on_the_first_volume_before_the_rest_arrive(self, tmp_path):
        builder = rars.RarBuilder(level=0, volume_size=16384)
        builder.add_bytes(b"unwanted", "testfile.bin")
        builder.add_bytes(os.urandom(60000), "show.mkv")
        volumes = builder.write(os.path.join(tmp_path, "show.part01.rar"))
        for volume in volumes[1:]:
            os.remove(volume)
        nzo = make_mock_nzo(encrypted=0)

        with mock.patch("sabnzbd.assembler.get_all_passwords", return_value=[]):
            encrypted, unwanted = check_encrypted_and_unwanted_files(nzo, os.fspath(volumes[0]))

        assert not encrypted
        assert unwanted == "testfile.bin"

    def test_unwanted_behind_header_encryption_uses_the_correct_password(self, config):
        config.pause_on_pwrar.return_value = False
        nzo = make_mock_nzo(encrypted=-1, correct_password=PASSWORD)

        encrypted, unwanted = check_encrypted_and_unwanted_files(
            nzo, os.path.join(SAB_DATA_DIR, "basic_rar5_64_header_blake2", "testfile.rar")
        )

        assert not encrypted
        assert unwanted == "testfile.bin"


class TestDelay:
    LIMIT = 100 * MEBI
    BUFFERS = 100

    @pytest.fixture
    def assembler(self):
        assembler = Assembler()
        assembler.new_limit(self.LIMIT)
        with (
            mock.patch.object(sabnzbd, "WriteMonitor", SimpleNamespace(throughput=0.0), create=True),
            mock.patch.object(sabnzbd, "BPSMeter", SimpleNamespace(bps=0.0), create=True),
        ):
            yield assembler

    def set_levels(self, assembler, cache_fill: float, buffers_in_use: int, enabled: bool = True):
        assembler.ready_bytes = {"nzf": int(self.LIMIT * cache_fill)}
        return mock.patch(
            "sabnzbd.assembler.sabctools.write_behind_stats",
            return_value={"enabled": enabled, "buffers": self.BUFFERS, "allocated": buffers_in_use + 5, "free": 5},
        )

    def test_no_delay_at_or_below_the_fill_level(self, assembler):
        in_use = int(self.BUFFERS * ASSEMBLER_DELAY_FILL)
        with self.set_levels(assembler, ASSEMBLER_DELAY_FILL, in_use):
            assert assembler.delay() == 0.0

    def test_write_behind_buffers_in_use_delay_with_an_empty_cache(self, assembler):
        with self.set_levels(assembler, 0.0, self.BUFFERS - 5):
            assert assembler.delay() > 0.0

    def test_the_fuller_of_the_two_decides(self, assembler):
        with self.set_levels(assembler, 0.95, 0):
            cache_only = assembler.delay()
        with self.set_levels(assembler, 0.6, 95):
            assert assembler.delay() == pytest.approx(cache_only)

    def test_write_behind_delays_without_a_cache_limit(self, assembler):
        assembler.new_limit(0)
        with self.set_levels(assembler, 0.0, self.BUFFERS - 5):
            assert assembler.delay() > 0.0

    def test_disabled_write_behind_is_ignored(self, assembler):
        with self.set_levels(assembler, 0.0, self.BUFFERS - 5, enabled=False):
            assert assembler.delay() == 0.0

    def test_the_delay_is_capped(self, assembler):
        with self.set_levels(assembler, 0.0, self.BUFFERS):
            assert assembler.delay() == ASSEMBLER_MAX_DELAY
