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
tests.test_nzbfile - Testing functions in nzb/file.py
"""

import pickle
import sys
from datetime import datetime
from unittest import mock

import pytest

import sabnzbd
from sabnzbd.nzb import NzbFile, NzbObject
from tests.testhelper import SAB_CACHE_DIR


@pytest.mark.usefixtures("clean_cache_dir")
class TestNzbFile:
    @pytest.mark.config({"download_dir": SAB_CACHE_DIR})
    @pytest.mark.parametrize(
        "filenames",
        [
            [
                "hello.world.par2",
                "hello.world.part01.rar",
                "hello.world.part02.rar",
                "hello.world.part03.rar",
                "hello.world.sample.mkv",
                "hello.world.sfv",
                "hello.world.nfo",
                "hello.world.vol000-001.par2",
                "hello.world.vol001-003.par2",
            ],
            [
                "a.s01e01.par2",
                "a.s01e01.vol000-001.par2",
                "a.s01e01.vol001-003.par2",
                "a.s01e02.par2",
                "a.s01e02.vol000-001.par2",
                "a.s01e02.rar",
                "a.s01e02.vol000-001.par2",
                "a.s01e03.rar",
                "a.s01e03.r00",
                "a.s01e01.rar",
                "a.s01e01.sfv",
                "a.s01e03.r01",
                "a.s01e02.r00",
                "a.s01e03.par2",
                "a.s01e01.sample.mkv",
                "a.s01e02.sample.mkv",
                "a.s01e03.sample.mkv",
            ],
        ],
    )
    def test_sort_is_consistent(self, filenames: list[str]):
        """Test sorting of nzb files is deterministic, this is that the order of input does not matter."""
        nzo = NzbObject("test")

        def make_nzf(filename: str):
            return NzbFile(
                date=datetime.now(),
                subject=filename,
                raw_article_db=[(filename, 0)],
                file_bytes=0,
                nzo=nzo,
            )

        files1 = [make_nzf(filename) for filename in filenames]
        files2 = [make_nzf(filename) for filename in reversed(filenames)]

        files1.sort()
        files2.sort()

        assert [f.filename for f in files1] == [f.filename for f in files2]

    @pytest.mark.config({"download_dir": SAB_CACHE_DIR})
    def test_remove_article_releases_table(self):
        """The articles dict never shrinks on pop, so it is cleared once the file is done"""
        nzo = NzbObject("test")
        nzf = NzbFile(datetime.now(), "file.bin", [("a", 10), ("b", 10), ("c", 10)], 30, nzo)
        nzf.finish_import()
        nzf.import_finished = True
        articles = list(nzf.articles)
        assert len(articles) == 3
        size_before = sys.getsizeof(nzf.articles)

        assert not nzf.remove_article(articles[0], True)
        assert not nzf.remove_article(articles[1], True)
        assert nzf.remove_article(articles[2], True)
        assert not nzf.articles
        assert sys.getsizeof(nzf.articles) < size_before
        assert nzf.bytes_left == 0
        # Removing again is harmless and still reports done
        assert nzf.remove_article(articles[2], True)
        # Articles stay reachable for the assembler and par2
        assert len(nzf.decodetable) == 3

    @pytest.mark.config({"download_dir": SAB_CACHE_DIR})
    def test_restored_articles_share_file_lock(self):
        """Finished articles are not in nzf.articles, but must still share the file lock"""
        nzo = NzbObject("test")
        nzf = NzbFile(datetime.now(), "file.bin", [("a", 10), ("b", 10), ("c", 10)], 30, nzo)
        nzf.finish_import()
        nzf.remove_article(nzf.decodetable[0], True)
        assert len(nzf.articles) == 2

        # Restore the state like the queue file does, the nzo is not part of this test
        state = nzf.__getstate__()
        state["nzo"] = None
        with mock.patch.object(sabnzbd, "Downloader", mock.Mock(servers=[]), create=True):
            restored = NzbFile.__new__(NzbFile)
            restored.__setstate__(pickle.loads(pickle.dumps(state)))

        assert len(restored.decodetable) == 3
        assert all(article.lock is restored.lock for article in restored.decodetable)

    @pytest.mark.config({"download_dir": SAB_CACHE_DIR})
    @pytest.mark.parametrize("import_finished", [True, False])
    def test_article_count_after_a_restart(self, import_finished):
        """Only the first article is known until the import is finished"""
        nzo = NzbObject("test")
        nzf = NzbFile(datetime.now(), "file.bin", [("a", 10), ("b", 10), ("c", 10)], 30, nzo)
        assert nzf.article_count == 3
        if import_finished:
            nzf.finish_import()

        state = nzf.__getstate__()
        state["nzo"] = None
        with mock.patch.object(sabnzbd, "Downloader", mock.Mock(servers=[]), create=True):
            restored = NzbFile.__new__(NzbFile)
            restored.__setstate__(pickle.loads(pickle.dumps(state)))

        if import_finished:
            assert restored.article_count == 3
        else:
            assert restored.article_count is None
            restored.nzo = nzo
            restored.finish_import()
            assert restored.article_count == 3

    @pytest.mark.config({"download_dir": SAB_CACHE_DIR})
    def test_a_failed_write_leaves_the_file_unverified(self):
        nzf = NzbFile(datetime.now(), "file.bin", [("a", 10), ("b", 10)], 20, NzbObject("test"))
        nzf.finish_import()
        for article in nzf.decodetable:
            article.on_disk, article.crc32, article.decoded_size = True, 1, 10
        nzf.finalize_crc32()
        assert nzf.crc32 is not None
        assert nzf.on_disk() is None

        nzf.write_failed = True
        nzf.finalize_crc32()
        assert nzf.crc32 is None
        assert [article.crc32 for article in nzf.decodetable] == [None, None]
        assert nzf.on_disk() == [False, False]
        assert nzf.__getstate__()["write_failed"] is True

    @pytest.mark.config({"download_dir": SAB_CACHE_DIR})
    def test_a_file_with_only_its_first_article_loaded_is_not_complete(self):
        """A job can be aborted before the other articles of a file are loaded"""
        nzf = NzbFile(datetime.now(), "file.bin", [("a", 10), ("b", 10)], 20, NzbObject("test"))
        nzf.decodetable[0].on_disk = True
        assert not nzf.import_finished
        assert nzf.on_disk() == [False]
        # Found complete by a Retry, which does not load the articles
        nzf.assembled = True
        assert nzf.on_disk() is None

    @pytest.mark.config({"download_dir": SAB_CACHE_DIR})
    def test_a_packed_file_is_retried_in_full(self):
        """Without offsets the missing articles left no gap that can be filled"""
        nzf = NzbFile(datetime.now(), "file.bin", [("a", 10), ("b", 10)], 20, NzbObject("test"))
        nzf.finish_import()
        nzf.decodetable[1].on_disk = True
        assert nzf.on_disk() == [False, True]
        nzf.direct_written = False
        assert nzf.on_disk() == [False, False]
        nzf.decodetable[0].on_disk = True
        assert nzf.on_disk() is None

    @pytest.mark.config({"download_dir": SAB_CACHE_DIR})
    @pytest.mark.parametrize(
        "crc32, failed, on_disk",
        [
            (1, False, None),  # Offset is wrong
            (None, False, None),  # Decoded to more than its offsets allow
            (None, True, [False, False, False]),  # Damaged
        ],
    )
    def test_overlapping_articles_are_not_trusted(self, crc32, failed, on_disk):
        """One was written over the other, so neither the crc32 nor a retry can rely on them"""
        nzf = NzbFile(datetime.now(), "file.bin", [("a", 10), ("b", 10), ("c", 10)], 30, NzbObject("test"))
        nzf.finish_import()
        for index, article in enumerate(nzf.decodetable):
            article.on_disk, article.crc32, article.decoded_size = True, 1, 10
            article.data_begin, article.data_size = index * 10, 10
        nzf.finalize_crc32()
        assert nzf.crc32 is not None
        assert nzf.direct_written

        # Restored from an old queue
        nzf.decodetable[2].data_begin = None
        nzf.finalize_crc32()
        assert nzf.direct_written

        overlapping = nzf.decodetable[1]
        overlapping.data_begin, overlapping.crc32 = 5, crc32
        overlapping.failed, overlapping.on_disk = failed, not failed
        # Post-processing can run again when more par2 is downloaded
        for _ in range(2):
            nzf.finalize_crc32()
            assert nzf.crc32 is None
            assert not nzf.direct_written
            assert nzf.on_disk() == on_disk
