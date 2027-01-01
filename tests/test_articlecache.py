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
tests.test_articlecache - Testing functions in articlecache.py
"""

import os
import threading
from unittest import mock

import pytest

import sabnzbd
from sabnzbd.articlecache import ArticleCache
from sabnzbd.constants import ASSEMBLER_DELAY_FILL, MEBI
from sabnzbd.nzb import Article
from tests.testhelper import make_mock_nzo

LIMIT = 100 * MEBI


class TestArticleCache:
    @pytest.fixture
    def cache(self, monkeypatch):
        cache = ArticleCache()
        cache.change_direct_write(True)
        cache.new_limit(LIMIT)
        monkeypatch.setattr(sabnzbd, "Downloader", mock.Mock(), raising=False)
        sabnzbd.Downloader.no_active_jobs.return_value = False
        # The file cannot be written to yet
        monkeypatch.setattr(sabnzbd, "Assembler", mock.Mock(), raising=False)
        sabnzbd.Assembler.assemble_article.return_value = False
        return cache

    @pytest.fixture
    def nzo(self, tmp_path):
        return make_mock_nzo(
            admin_path=str(tmp_path), pp_or_finished=False, saved_articles=set(), lock=threading.RLock()
        )

    @staticmethod
    def _save(cache, nzo, data: bytes, nzf=None) -> Article:
        nzf = nzf or mock.Mock(nzo=nzo, type="yenc", file_size=100)
        article = Article("foo@bar", len(data), nzf)
        article.data_begin, article.data_size, article.decoded_size = 0, len(data), len(data)
        cache.save_article(article, bytearray(data))
        return article

    def test_flushed_once_the_downloader_is_held_back(self, cache):
        assert cache.reserve_space(int(LIMIT * ASSEMBLER_DELAY_FILL))
        assert not cache.should_flush()
        assert cache.reserve_space(1)
        assert cache.should_flush()

    def test_flushed_when_nothing_is_downloading(self, cache):
        sabnzbd.Downloader.no_active_jobs.return_value = True
        assert not cache.should_flush()
        assert cache.reserve_space(1)
        assert cache.should_flush()

    def test_flush_asks_for_every_file_once(self, cache, nzo):
        first, second = (self._save(cache, nzo, b"data").nzf for _ in range(2))
        self._save(cache, nzo, b"more", first)
        # Has no position, so it has to wait for the articles before it
        self._save(cache, nzo, b"uu", mock.Mock(nzo=nzo, type="uu"))
        cache.flush_cache()
        calls = sabnzbd.Assembler.process.call_args_list
        assert [call.args for call in calls] == [(nzo, first), (nzo, second)]
        assert all(call.kwargs["allow_non_contiguous"] for call in calls)

    @pytest.mark.parametrize("to_disk", [False, True])
    def test_saved_data_can_be_loaded_or_purged(self, cache, nzo, tmp_path, to_disk):
        loaded, purged = self._save(cache, nzo, b"hello"), self._save(cache, nzo, b"world!")
        assert cache.cache_info() == (2, 11, LIMIT)
        if to_disk:
            cache.flush_articles()
            assert cache.cache_info() == (0, 0, LIMIT)
        assert len(os.listdir(tmp_path)) == (2 if to_disk else 0)

        assert cache.load_article(loaded) == b"hello"
        assert nzo.saved_articles == {purged}
        cache.purge_articles([purged])
        assert cache.cache_info() == (0, 0, LIMIT)
        assert os.listdir(tmp_path) == []
        assert not cache.load_article(purged)

    def test_goes_to_disk_when_the_cache_is_full(self, cache, nzo, tmp_path):
        cache.new_limit(5)
        in_memory, on_disk = self._save(cache, nzo, b"hello"), self._save(cache, nzo, b"world")
        assert cache.cache_info() == (1, 5, 5)
        assert len(os.listdir(tmp_path)) == 1
        assert [cache.load_article(article) for article in (in_memory, on_disk)] == [b"hello", b"world"]

    def test_nothing_is_saved_for_a_finished_job(self, cache, nzo, tmp_path):
        nzo.pp_or_finished = True
        self._save(cache, nzo, b"hello")
        assert cache.cache_info() == (0, 0, LIMIT)
        assert os.listdir(tmp_path) == []
        assert not nzo.saved_articles

    def test_size_is_correct_if_an_article_is_saved_during_a_flush(self, cache, nzo):
        self._save(cache, nzo, b"hello")

        def save_another(*_):
            sabnzbd.Assembler.assemble_article.side_effect = None
            self._save(cache, nzo, b"world!")
            return False

        sabnzbd.Assembler.assemble_article.side_effect = save_another
        cache.flush_articles()
        assert cache.cache_info() == (0, 0, LIMIT)

    def test_nothing_is_left_if_the_job_is_deleted_during_a_save(self, cache, nzo):
        def purge():
            with nzo.lock:
                cache.purge_articles(nzo.saved_articles)

        def delete_job(_):
            deleting.start()
            # Has to wait for the save to finish
            deleting.join(timeout=0.2)

        deleting = threading.Thread(target=purge)
        nzf = mock.Mock(nzo=nzo, type="yenc", file_size=100)
        nzf.change_ready_bytes.side_effect = delete_job
        self._save(cache, nzo, b"hello", nzf)
        deleting.join()
        assert cache.cache_info() == (0, 0, LIMIT)
