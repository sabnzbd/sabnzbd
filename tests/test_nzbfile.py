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
import threading
import sys
from datetime import datetime
from types import SimpleNamespace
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

    @pytest.mark.parametrize(
        "ranges, expected",
        [
            ([(150, 100), (400, 50)], [True, False, False, True, False]),
            ([(100, 100)], [True, False, True, True, True]),
            ([(0, 0)], [True, True, True, True, True]),
            ([], [True, True, True, True, True]),
        ],
    )
    def test_forget_failed_writes(self, ranges, expected):
        nzf = NzbFile.__new__(NzbFile)
        nzf.lock = threading.RLock()
        nzf.failed_writes = []
        nzf.is_par2 = False
        nzf.nzo = SimpleNamespace(lock=threading.RLock(), bytes_missing=0)
        nzf.decodetable = [
            SimpleNamespace(on_disk=True, data_begin=begin, data_size=100, crc32=1, bytes=130)
            for begin in range(0, 500, 100)
        ]
        nzf.forget_failed_writes(ranges)
        assert [article.on_disk for article in nzf.decodetable] == expected
        assert [article.crc32 is not None for article in nzf.decodetable] == expected
        assert nzf.nzo.bytes_missing == 130 * expected.count(False)

    def test_failed_writes_to_a_par2_file_are_not_counted_as_missing(self):
        nzf = NzbFile.__new__(NzbFile)
        nzf.lock = threading.RLock()
        nzf.failed_writes = []
        nzf.is_par2 = True
        nzf.nzo = SimpleNamespace(lock=threading.RLock(), bytes_missing=0)
        nzf.decodetable = [SimpleNamespace(on_disk=True, data_begin=0, data_size=100, crc32=1, bytes=130)]
        nzf.forget_failed_writes([(0, 100)])
        assert nzf.decodetable[0].on_disk is False
        assert nzf.nzo.bytes_missing == 0

    def test_forget_failed_writes_skips_articles_without_a_known_position(self):
        nzf = NzbFile.__new__(NzbFile)
        nzf.lock = threading.RLock()
        nzf.failed_writes = []
        nzf.decodetable = [
            SimpleNamespace(on_disk=False, data_begin=0, data_size=100),
            SimpleNamespace(on_disk=True, data_begin=0, data_size=0),
        ]
        nzf.forget_failed_writes([(0, 100)])
        assert [article.on_disk for article in nzf.decodetable] == [False, True]

    def test_an_article_streamed_over_an_earlier_failed_write_is_not_on_disk(self):
        nzf = NzbFile.__new__(NzbFile)
        nzf.lock = threading.RLock()
        nzf.failed_writes = []
        nzf.is_par2 = False
        nzf.nzo = SimpleNamespace(lock=threading.RLock(), bytes_missing=0)
        nzf.decodetable = []
        nzf.forget_failed_writes([(150, 100)])

        overlapping = SimpleNamespace(on_disk=False, data_begin=100, data_size=100, crc32=1, bytes=130)
        clear = SimpleNamespace(on_disk=False, data_begin=300, data_size=100, crc32=1, bytes=130)
        nzf.streamed_to_disk(overlapping)
        nzf.streamed_to_disk(clear)

        assert (overlapping.on_disk, overlapping.crc32) == (False, None)
        assert (clear.on_disk, clear.crc32) == (True, 1)
        assert nzf.nzo.bytes_missing == 130
