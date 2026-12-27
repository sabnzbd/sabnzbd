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
import os
import threading
import weakref
from io import BytesIO
from types import SimpleNamespace
from typing import NamedTuple, Optional
from unittest import mock
from zlib import crc32

import pytest
import rars
import sabctools

import sabnzbd
import sabnzbd.decoder as decoder
from sabnzbd.articlecache import ArticleCache
from sabnzbd.assembler import Assembler, check_encrypted_and_unwanted_files
from sabnzbd.constants import (
    ASSEMBLER_MAX_IDLE_WRITERS,
    ANFO,
    ASSEMBLER_DELAY_FILL,
    ASSEMBLER_MAX_DELAY,
    GIGI,
    MEBI,
    Status,
)
from sabnzbd.filesystem import Diskspace, save_data
from sabnzbd.misc import pp_to_opts
from sabnzbd.newswrapper import NewsWrapper
from sabnzbd.nzb import Article, NzbFile, NzbObject
from sabnzbd.nzb.file import KEPT_WRITERS, WRITERS, close_all_writers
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

    def test_append_after_a_damaged_article_with_a_wrong_offset(self, assembler):
        """The header of a damaged article cannot move the articles after it"""
        self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello")),
                self._make_article(self.nzf, offset=10, data=bytearray(b"wrong")),
                self._make_article(self.nzf, offset=10, data=bytearray(b"12345")),
            ],
        )
        damaged = self.nzf.decodetable[1]
        damaged.failed, damaged.crc32 = True, None
        self.nzo.saved_articles.add(damaged)
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=False)
        with open(self.nzf.filepath, "rb") as f:
            assert f.read() == b"hello" + bytes(5) + b"12345"
        assert self.nzf.direct_written

    def test_append_fills_the_gap_of_a_retried_file(self, assembler):
        """The articles a retry found on disk have no offset or size"""
        self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello"), decoded=False),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world")),
                self._make_article(self.nzf, offset=10, data=bytearray(b"12345"), decoded=False),
            ],
        )
        with open(self.nzf.filepath, "wb") as f:
            f.write(b"hello" + bytes(5) + b"12345")
        for article in (self.nzf.decodetable[0], self.nzf.decodetable[2]):
            article.on_disk = True
            article.data_begin = article.data_size = article.decoded_size = article.crc32 = None
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=False)
        with open(self.nzf.filepath, "rb") as f:
            assert f.read() == b"helloworld12345"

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

    def test_a_finished_file_is_flushed_before_it_is_assembled(self, assembler):
        self._make_request(self.nzf, [self._make_article(self.nzf, offset=0, data=bytearray(b"hello"))])
        assembled_at_flush = []
        with mock.patch.object(
            NzbFile, "flush_writer", autospec=True, side_effect=lambda nzf: assembled_at_flush.append(nzf.assembled)
        ):
            Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=True)
        assert assembled_at_flush == [False]

    def test_a_finished_file_can_still_be_imported(self, assembler):
        """The job can be restored from before the file was imported, if it was not saved since"""
        self._make_request(self.nzf, [self._make_article(self.nzf, offset=0, data=bytearray(b"hello"))])
        save_data([["second-article", 5]], self.nzf.nzf_id, self.nzo.admin_path)
        with mock.patch.object(Assembler, "diskspace_check"):
            sabnzbd.Assembler.process(self.nzo, self.nzf, file_done=True)
            sabnzbd.Assembler.stop()
            sabnzbd.Assembler.run()
        assert self.nzf.assembled

        self.nzf.finish_import()
        assert self.nzf.decodetable[-1].article == "second-article"

    def test_failed_write_on_the_last_pass_drops_the_crc(self, assembler):
        self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello")),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world")),
            ],
        )
        assembler.side_effect = [mock.DEFAULT, OSError(errno.ENOSPC, "No space left on device")]
        sabnzbd.Downloader.pause = mock.Mock()
        with mock.patch.object(Assembler, "diskspace_check"):
            sabnzbd.Assembler.process(self.nzo, self.nzf, file_done=True)
            sabnzbd.Assembler.stop()
            sabnzbd.Assembler.run()

        sabnzbd.Downloader.pause.assert_called_once()
        self.nzf.finalize_crc32()
        assert self.nzf.crc32 is None
        # The fixture expects every article to be written or lost
        self.nzf.decodetable[1].failed = True

    def test_no_stream_until_file_size_is_known(self, assembler, streaming):
        _data, expected = self._make_request(
            self.nzf,
            [
                self._make_article(self.nzf, offset=0, data=bytearray(b"hello")),
                self._make_article(self.nzf, offset=5, data=bytearray(b"world")),
            ],
        )
        self.nzf.file_size = None
        assert NewsWrapper.article_sink(None, self.nzf.decodetable[1]) is None
        assert not self.nzf.preallocated
        Assembler.assemble(self.nzo, self.nzf, file_done=True, allow_non_contiguous=False, direct_write=True)
        with open(self.nzf.filepath, "rb") as f:
            assert f.read() == expected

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
        self.nzf.close_writer()
        with mock.patch.object(NzbFile, "get_writer") as get_writer:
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
        self.nzf.close_writer()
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
        self.nzf.close_writer()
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


class TestDamagedArticle:
    """An article that failed its CRC check on every server still has data par2 can use"""

    SIZE = 10

    @pytest.fixture
    def download(self, monkeypatch, tmp_path):
        """Decode a file of 3 articles of which the second is damaged, and assemble it"""
        monkeypatch.setattr(NzbObject, "admin_path", str(tmp_path / "admin"))
        os.mkdir(tmp_path / "admin")
        monkeypatch.setattr(sabnzbd, "Downloader", mock.Mock(paused=False), raising=False)
        monkeypatch.setattr(sabnzbd, "ArticleCache", ArticleCache(), raising=False)
        monkeypatch.setattr(sabnzbd, "Assembler", Assembler(), raising=False)
        monkeypatch.setattr(sabnzbd, "NzbQueue", mock.Mock(), raising=False)
        monkeypatch.setattr(decoder, "search_new_server", mock.Mock(return_value=False))

        def run(cache_limit: int, direct_write: bool = True, stream: bool = False) -> tuple[NzbFile, bytes]:
            sabnzbd.ArticleCache.new_limit(cache_limit)
            sabnzbd.ArticleCache.change_direct_write(direct_write)
            sabnzbd.Assembler.direct_write = direct_write

            nzo = NzbObject("test.nzb")
            nzo.download_path = str(tmp_path)
            nzf = NzbFile(nzo.avg_date, "test.bin", [[str(i), self.SIZE] for i in range(3)], 3 * self.SIZE, nzo)
            nzf.finish_import()
            nzf.filename_checked = True
            nzf.filepath = str(tmp_path / "test.bin")
            nzo.add_nzf(nzf)

            def register(article: Article, success: bool):
                file_done, _ = nzo.remove_article(article, success)
                sabnzbd.Assembler.process(nzo, nzf, file_done, article=article)

            sabnzbd.NzbQueue.register_article = register

            expected = b""
            for index, article in enumerate(nzf.decodetable):
                payload = bytes([index + 1]) * self.SIZE
                encoded, crc = sabctools.yenc_encode(payload)
                if index == 1:
                    encoded = encoded.replace(b"\x2c", b"\x2d", 1)
                    payload = b"\x03" + payload[1:]
                expected += payload
                raw_data = (
                    f"222 0 <foo@bar>\r\n=ybegin part={index + 1} line=128 size={3 * self.SIZE} name=test.bin\r\n"
                    f"=ypart begin={index * self.SIZE + 1} end={(index + 1) * self.SIZE}\r\n".encode()
                    + encoded
                    + f"\r\n=yend size={self.SIZE} part={index + 1} pcrc32={crc:08x}\r\n.\r\n".encode()
                )
                article.tries = 1
                writer = None
                if stream and index:
                    writer = nzf.get_writer(stream=True)
                dec = sabctools.Decoder(len(raw_data))
                dec.expect(None, writer)
                BytesIO(raw_data).readinto(dec)
                dec.process(len(raw_data))
                decoder.decode(article, next(dec))

            sabnzbd.Assembler.stop()
            sabnzbd.Assembler.run()
            return nzf, expected

        return run

    @pytest.mark.parametrize(
        "route",
        [
            {"cache_limit": MEBI},
            {"cache_limit": 0},
            {"cache_limit": MEBI, "stream": True},
            {"cache_limit": MEBI, "direct_write": False},
            {"cache_limit": 0, "direct_write": False},
        ],
        ids=["cached", "no_cache", "streamed", "append_cached", "append_no_cache"],
    )
    def test_written_but_downloaded_again_on_a_retry(self, download, route):
        nzf, expected = download(**route)
        with open(nzf.filepath, "rb") as f:
            assert f.read() == expected
        assert nzf.direct_written

        damaged = nzf.decodetable[1]
        assert damaged.failed
        assert damaged.crc32 is None
        assert nzf.on_disk() == [True, False, True]

        assert sabnzbd.ArticleCache.cache_info().article_sum == 0
        assert sabnzbd.ArticleCache.cache_info().cache_size == 0
        assert not nzf.nzo.saved_articles

    def test_without_a_position_is_not_kept(self, download, monkeypatch):
        """A uu article does not say where its data belongs"""
        monkeypatch.setattr(decoder, "decode_uu", mock.Mock(side_effect=decoder.BadData(bytearray(b"damaged"))))
        nzf, _ = download(cache_limit=MEBI)
        article = Article("uu", self.SIZE, nzf)
        sabnzbd.NzbQueue.register_article = mock.Mock()
        decoder.decode(article, mock.Mock(format=sabctools.EncodingFormat.UU))
        sabnzbd.NzbQueue.register_article.assert_called_once_with(article, False)
        assert sabnzbd.ArticleCache.cache_info().article_sum == 0
        assert not article.decoded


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


class TestWriter:
    """Every write to a file shares one writer. The risks are all about lifetime: a file still
    open when post-processing needs it, or opened again once it is gone."""

    @pytest.fixture
    def make_nzf(self, tmp_path):
        files = []

        def make(name: str) -> NzbFile:
            nzf = NzbFile(date=nzo.avg_date, subject=name, raw_article_db=[], file_bytes=0, nzo=nzo)
            nzf.filepath = str(tmp_path / name)
            nzo.add_nzf(nzf)
            files.append(nzf)
            return nzf

        with mock.patch.object(NzbObject, "admin_path", new_callable=mock.PropertyMock, return_value=str(tmp_path)):
            nzo = NzbObject("test.nzb")
            yield make
        WRITERS.clear()
        KEPT_WRITERS.clear()

    def test_the_same_writer_is_reused(self, make_nzf):
        one, two = make_nzf("one"), make_nzf("two")
        assert one.get_writer() is one.get_writer(stream=True)
        assert one.get_writer() is not two.get_writer()

    def test_a_closed_file_gets_a_new_writer(self, make_nzf):
        """Such as a par2 file added back to the queue"""
        nzf = make_nzf("closed")
        writer = nzf.get_writer()
        nzf.close_writer()
        assert writer.closed is True
        assert nzf.get_writer().closed is False

    def test_close_writer_waits_for_a_close_in_progress(self, make_nzf):
        nzf = make_nzf("closing")
        lock = threading.Lock()
        closing = threading.Event()
        finish = threading.Event()

        class Writer:
            def flush(self):
                pass

            def close(self):
                with lock:
                    closing.set()
                    finish.wait(10)

        WRITERS[nzf.nzf_id] = writer = Writer()
        first = threading.Thread(target=nzf.close_writer)
        second = threading.Thread(target=nzf.close_writer)
        first.start()
        assert closing.wait(10)
        try:
            second.start()
            second.join(0.2)
            assert second.is_alive()
        finally:
            finish.set()
            first.join(10)
            second.join(10)
        del writer

    def test_close_writer_is_safe_without_one(self, make_nzf):
        nzf = make_nzf("never_opened")
        nzf.close_writer()
        assert not os.path.exists(nzf.filepath)

    def test_close_writers(self, make_nzf):
        """Runs as a job completes, just before post-processing reads, renames or deletes its files"""
        files = [make_nzf("one"), make_nzf("two"), make_nzf("never_opened")]
        writers = [nzf.get_writer() for nzf in files[:2]]
        files[0].nzo.close_writers()
        assert all(writer.closed for writer in writers)
        assert not os.path.exists(files[2].filepath)

    def test_close_all_writers(self, make_nzf):
        """On shutdown, as a restart keeps the process and every file it has open"""
        writers = [make_nzf("shutdown%d" % index).get_writer() for index in range(5)]
        close_all_writers()
        assert all(writer.closed for writer in writers)

    def test_only_the_last_opened_files_stay_open(self, make_nzf):
        """The first article of every file is written long before the rest of the file"""
        files = [make_nzf("file%d" % index) for index in range(ASSEMBLER_MAX_IDLE_WRITERS + 10)]
        for nzf in files:
            nzf.get_writer()
        assert list(WRITERS) == [nzf.nzf_id for nzf in files[10:]]

    def test_a_busy_file_does_not_close_the_others(self, make_nzf):
        idle, busy = make_nzf("idle"), make_nzf("busy")
        writer = weakref.ref(idle.get_writer())
        for _ in range(ASSEMBLER_MAX_IDLE_WRITERS * 2):
            busy.get_writer()

        assert idle.get_writer() is writer()
        assert list(KEPT_WRITERS) == [idle.get_writer(), busy.get_writer()]

    @pytest.mark.parametrize("failed", [False, True])
    def test_only_a_finished_or_failed_file_makes_room(self, make_nzf, failed):
        idle = [make_nzf("idle%d" % index) for index in range(ASSEMBLER_MAX_IDLE_WRITERS - 1)]
        writers = [weakref.ref(nzf.get_writer()) for nzf in idle]
        for index in range(20):
            nzf = make_nzf("other%d" % index)
            nzf.get_writer()
            if failed:
                WRITERS[nzf.nzf_id] = writer = mock.Mock(closed=False)
                writer.flush.side_effect = OSError(errno.EIO, "Input/output error")
                writer.failed_ranges.return_value = []
                KEPT_WRITERS[-1] = writer
            nzf.close_writer()

        assert all(writer() for writer in writers)
        assert len(KEPT_WRITERS) == len(idle)

    def test_a_file_in_use_stays_open(self, make_nzf):
        """A request keeps its writer until the response arrives, and the next one for the same
        file must not open it a second time"""
        nzf = make_nzf("streaming")
        decoder = sabctools.Decoder(1024)
        decoder.expect(None, nzf.get_writer(stream=True))
        writer = weakref.ref(nzf.get_writer())
        for index in range(ASSEMBLER_MAX_IDLE_WRITERS):
            make_nzf("other%d" % index).get_writer()

        assert nzf.get_writer(stream=True) is writer()
        assert writer().write(b"still open", 0) == 10
        nzf.close_writer()
        assert writer().closed is True

    @mock.patch("sabnzbd.nzb.file.ASSEMBLER_MAX_STREAM_WRITERS", ASSEMBLER_MAX_IDLE_WRITERS + 8)
    def test_with_too_many_files_open_a_stream_decodes_to_memory(self, make_nzf):
        decoder = sabctools.Decoder(1024)
        for index in range(ASSEMBLER_MAX_IDLE_WRITERS + 8):
            decoder.expect(None, make_nzf("busy%d" % index).get_writer(stream=True))

        nzf = make_nzf("one_more")
        assert nzf.get_writer(stream=True) is None
        # The assembler still gets one
        assert nzf.get_writer() is not None

    @pytest.mark.parametrize("is_par2, finished", [(False, False), (True, False), (False, True)])
    @pytest.mark.parametrize("method", ["flush_writer", "close_writer"])
    def test_a_failed_write_is_recorded_once(self, make_nzf, caplog, method, is_par2, finished):
        nzf = make_nzf("failed")
        nzf.is_par2 = is_par2
        nzf.nzo = mock.Mock(lock=threading.RLock(), bytes_missing=0, pp_or_finished=finished)
        WRITERS[nzf.nzf_id] = writer = mock.Mock()
        KEPT_WRITERS.append(writer)
        writer.flush.side_effect = OSError(errno.EIO, "Input/output error", nzf.filepath)
        writer.failed_ranges.return_value = [(150, 100), (400, 50)]

        getattr(nzf, method)()
        getattr(nzf, method)()

        assert nzf.write_failed is True
        assert nzf.nzo.bytes_missing == (0 if is_par2 else 150)
        assert sum("Disk error" in record.getMessage() for record in caplog.records) == (0 if finished else 1)
        assert writer not in KEPT_WRITERS
        assert nzf.get_writer() is not writer

    def test_concurrent_get_writer_returns_one_writer(self, make_nzf):
        """Receive threads and the assembler thread both reach for the same file"""
        nzf = make_nzf("contended")
        seen = []
        barrier = threading.Barrier(8)

        def fetch():
            barrier.wait()
            seen.append(nzf.get_writer())

        threads = [threading.Thread(target=fetch) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert len(seen) == 8
        assert len({id(writer) for writer in seen}) == 1

    def test_postponed_par2_is_closed_before_post_processing(self, tmp_path):
        """A par2 volume moved to extrapars after its first article was written never finishes,
        and post-processing deletes it once the set verifies"""
        with (
            mock.patch.object(NzbObject, "admin_path", new_callable=mock.PropertyMock, return_value=str(tmp_path)),
            mock.patch.object(sabnzbd, "NzbQueue", create=True),
            mock.patch.object(sabnzbd, "PostProcessor", create=True) as postprocessor,
        ):
            assembler = Assembler()
            nzo = NzbObject("test.nzb")
            nzo.download_path = str(tmp_path)
            nzo.repair = True
            for name in ("setname.mkv", "setname.vol00+01.par2"):
                nzf = NzbFile(date=nzo.avg_date, subject=name, raw_article_db=[], file_bytes=0, nzo=nzo)
                nzf.filepath = os.path.join(nzo.download_path, nzf.filename)
                nzo.add_nzf(nzf)
            data, volume = nzo.files
            writers = [nzf.get_writer() for nzf in (data, volume)]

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
    def test_a_stream_does_not_reopen_a_finished_file(self, make_nzf, deleted, removed_from_queue):
        nzf = make_nzf("finished")
        nzf.deleted = deleted
        nzf.nzo.removed_from_queue = removed_from_queue

        assert nzf.get_writer(stream=True) is None
        assert not os.path.exists(nzf.filepath)
        # The assembler still writes what is left of it
        assert nzf.get_writer() is not None

    def test_a_deleted_job_gets_no_new_writer(self, make_nzf):
        nzf = make_nzf("deleted")
        nzf.nzo.status = Status.DELETED

        with pytest.raises(FileNotFoundError):
            nzf.get_writer()
        assert not WRITERS
        assert not os.path.exists(nzf.filepath)


class TestReadyBytes:
    @pytest.fixture
    def nzf(self, tmp_path):
        with mock.patch.object(NzbObject, "admin_path", new_callable=mock.PropertyMock, return_value=str(tmp_path)):
            nzo = NzbObject("test.nzb")
            yield NzbFile(date=nzo.avg_date, subject="ready", raw_article_db=[], file_bytes=0, nzo=nzo)

    def test_never_negative(self, nzf):
        """An article decoded before a restart is written without having been counted"""
        nzf.change_ready_bytes(100)
        nzf.change_ready_bytes(-60)
        assert nzf.ready_bytes == 40
        nzf.change_ready_bytes(-60)
        assert nzf.ready_bytes == 0

    @pytest.mark.parametrize("registered_first", [True, False])
    def test_a_damaged_article_is_counted_as_missing_once(self, nzf, registered_first):
        """The assembler can give up on it before or after the decoder registers it"""
        article = Article("foo@bar", 100, nzf)
        nzf.articles[article] = article
        steps = [lambda: nzf.nzo.remove_article(article, success=False), lambda: nzf.lose_article(article)]
        for step in steps if registered_first else reversed(steps):
            step()
        assert article.failed
        assert nzf.nzo.bytes_missing == 100

    @pytest.mark.parametrize("data, file_size", [(None, 100), (b"x" * 100, 50)])
    @pytest.mark.parametrize("is_par2", [False, True])
    def test_an_article_given_up_on_is_missing(self, nzf, tmp_path, data, file_size, is_par2):
        nzf.is_par2 = is_par2
        article = Article("foo@bar", 100, nzf)
        article.decoded, article.decoded_size, article.data_begin, article.data_size = True, 100, 0, 100
        nzf.decodetable = [article]
        nzf.type, nzf.file_size, nzf.filepath = "yenc", file_size, str(tmp_path / "ready")
        nzf.change_ready_bytes(100)
        with (
            mock.patch.object(sabnzbd, "ArticleCache", mock.Mock(), create=True) as cache,
            mock.patch.object(sabnzbd, "Downloader", SimpleNamespace(paused=False), create=True),
        ):
            cache.load_article.return_value = data
            Assembler.assemble(nzf.nzo, nzf, file_done=False, allow_non_contiguous=False, direct_write=True)
        assert article.failed
        assert nzf.ready_bytes == 0
        assert nzf.nzo.bytes_missing == (0 if is_par2 else 100)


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
    LIMIT = int(100 * MEBI)
    BUFFERS = 100

    @pytest.fixture
    def assembler(self):
        assembler = Assembler()
        self.cache_limit = self.LIMIT
        with (
            mock.patch.object(sabnzbd, "ArticleCache", mock.Mock(), create=True),
            mock.patch.object(sabnzbd, "WriteMonitor", SimpleNamespace(throughput=0.0), create=True),
            mock.patch.object(sabnzbd, "BPSMeter", SimpleNamespace(bps=0.0), create=True),
        ):
            yield assembler

    def set_levels(self, assembler, cache_fill: float, buffers_in_use: int):
        sabnzbd.ArticleCache.cache_info.return_value = ANFO(1, int(self.LIMIT * cache_fill), self.cache_limit)
        return mock.patch(
            "sabnzbd.assembler.sabctools.write_behind_stats",
            return_value={"buffers": self.BUFFERS, "allocated": buffers_in_use + 5, "free": 5},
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
        self.cache_limit = 0
        with self.set_levels(assembler, 0.0, self.BUFFERS - 5):
            assert assembler.delay() > 0.0

    def test_the_delay_is_capped(self, assembler):
        with self.set_levels(assembler, 0.0, self.BUFFERS):
            assert assembler.delay() == ASSEMBLER_MAX_DELAY
