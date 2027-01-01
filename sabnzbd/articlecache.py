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
sabnzbd.articlecache - Article cache handling
"""

import logging
import threading
import struct
import time
from typing import Collection, Optional

import sabnzbd
import sabnzbd.cfg as cfg
from sabnzbd.decorators import synchronized
from sabnzbd.constants import (
    GIGI,
    ANFO,
    ARTICLE_CACHE_NON_CONTIGUOUS_FLUSH_PERCENTAGE,
    ARTICLE_CACHE_RESERVED_MEMORY,
)
from sabnzbd.nzb import Article, NzbFile
from sabnzbd.misc import to_units, get_memory

# Single operations on the article table are atomic.
# The counters need to be made atomic to ensure consistency.
ARTICLE_COUNTER_LOCK = threading.RLock()

_SECONDS_BETWEEN_FLUSHES = 0.5


class ArticleCache(threading.Thread):
    def __init__(self):
        super().__init__()
        self.shutdown = False
        self.__direct_write: bool = bool(cfg.direct_write())
        self.__cache_limit = 0
        self.__cache_size = 0
        self.__article_table: dict[Article, bytearray] = {}  # Dict of buffered articles
        self.__cache_size_cv: threading.Condition = threading.Condition(ARTICLE_COUNTER_LOCK)
        self.__last_flush: float = 0
        self.__non_contiguous_trigger: int = 0  # Force flush trigger

        # On 32 bit we only allow the user to set 1GB
        # For 64 bit we allow up to 4GB, in case somebody wants that
        self.__cache_upper_limit = GIGI
        if sabnzbd.MACOS or sabnzbd.WINDOWS or (struct.calcsize("P") * 8) == 64:
            self.__cache_upper_limit = 4 * GIGI

        # Whatever is configured also has to fit in the memory we are allowed to use,
        # leaving room for the rest of SABnzbd and anything else sharing the limit.
        # Skipped when memory could not be determined, we would end up without any cache
        if memory := get_memory():
            available = max(0, memory - ARTICLE_CACHE_RESERVED_MEMORY)
            self.__cache_upper_limit = min(self.__cache_upper_limit, available)

    def change_direct_write(self, direct_write: bool) -> None:
        self.__direct_write = direct_write

    def stop(self):
        self.shutdown = True
        with self.__cache_size_cv:
            self.__cache_size_cv.notify_all()

    def should_flush(self) -> bool:
        """
        Should we flush the cache?
        Only if direct write is supported and cache usage is over the upper limit.
        Or the downloader is paused and cache is not empty.
        """
        return (
            self.__direct_write
            and self.__cache_limit
            and (
                self.__cache_size > self.__non_contiguous_trigger
                or (self.__cache_size and sabnzbd.Downloader.no_active_jobs())
            )
        )

    def flush_cache(self) -> None:
        """In direct_write mode flush cache contents to file"""
        forced: set[NzbFile] = set()
        for article in self.__article_table.copy():
            if article.nzf in forced or not article.can_direct_write:
                continue
            forced.add(article.nzf)
            if time.monotonic() - self.__last_flush > 1:
                logging.debug("Forcing write of %s", article.nzf.filepath)
            sabnzbd.Assembler.process(article.nzf.nzo, article.nzf, allow_non_contiguous=True, article=article)
        self.__last_flush = time.monotonic()

    def run(self):
        while True:
            with self.__cache_size_cv:
                # The timeout is for when we are paused and no further articles arrive
                flush = self.__cache_size_cv.wait_for(
                    lambda: self.shutdown or self.should_flush(),
                    timeout=5.0,
                )
            if self.shutdown:
                break
            if flush:
                self.flush_cache()
                time.sleep(_SECONDS_BETWEEN_FLUSHES)

    def cache_info(self):
        return ANFO(len(self.__article_table), self.__cache_size, self.__cache_limit)

    @synchronized(ARTICLE_COUNTER_LOCK)
    def new_limit(self, limit: int):
        """Called when cache limit changes"""
        if limit < 0:
            self.__cache_limit = self.__cache_upper_limit
        else:
            self.__cache_limit = min(limit, self.__cache_upper_limit)
        self.__non_contiguous_trigger = int(self.__cache_limit * ARTICLE_CACHE_NON_CONTIGUOUS_FLUSH_PERCENTAGE)
        if self.__cache_limit:
            logging.debug("Article cache trigger:%s", to_units(self.__non_contiguous_trigger))

    @synchronized(ARTICLE_COUNTER_LOCK)
    def reserve_space(self, data_size: int) -> bool:
        """Reserve space in the cache"""
        if (usage := self.__cache_size + data_size) > self.__cache_limit:
            return False
        self.__cache_size = usage
        # Waking up the thread for every article is expensive
        if usage > self.__non_contiguous_trigger:
            self.__cache_size_cv.notify_all()
        return True

    @synchronized(ARTICLE_COUNTER_LOCK)
    def free_reserved_space(self, data_size: int):
        """Remove previously reserved space"""
        self.__cache_size -= data_size

    def save_article(self, article: Article, data: bytearray):
        """Save article in cache, either memory or disk"""
        nzf = article.nzf

        # Hold the lock until the article is cached, so purge_data cannot miss it
        with nzf.nzo.lock:
            # Skip if already post-processing or fully finished
            if nzf.nzo.pp_or_finished:
                return

            # Register article for bookkeeping in case the job is deleted
            nzf.nzo.saved_articles.add(article)

            # Count the decoded bytes before they can be written, so the assembler always
            # removes bytes that were added, even when we write straight to disk below
            nzf.change_ready_bytes(article.decoded_size or 0)

            # Write the first-fetched articles to temporary file unless downloading
            # of the rest of the parts has started or filename is verified.
            # Otherwise the cache could overflow.
            use_cache = not article.lowest_partnum or nzf.import_finished or nzf.filename_checked
            if use_cache and self.reserve_space(len(data)):
                self.__article_table[article] = data
                return

        # No data saved in memory, direct to disk
        self.__flush_article_to_disk(article, data)

    def load_article(self, article: Article) -> Optional[bytearray]:
        """Load the data of the article"""
        nzo = article.nzf.nzo

        if data := self.__article_table.pop(article, None):
            self.free_reserved_space(len(data))
        elif article.art_id:
            data = sabnzbd.filesystem.load_data(
                article.art_id, nzo.admin_path, remove=True, do_pickle=False, silent=True, mutable=True
            )
        with nzo.lock:
            nzo.saved_articles.discard(article)
        return data

    def flush_articles(self):
        logging.debug("Saving %s cached articles to disk", len(self.__article_table))
        while self.__article_table:
            try:
                article, data = self.__article_table.popitem()
                self.free_reserved_space(len(data))
                self.__flush_article_to_disk(article, data)
            except KeyError:
                # Could fail if already deleted by purge_articles or load_data
                logging.debug("Failed to flush item from cache, probably already deleted or written to disk")

    def purge_articles(self, articles: Collection[Article]):
        """Remove all saved articles, from memory and disk"""
        logging.debug("Purging %s articles from the cache/disk", len(articles))
        for article in articles:
            if data := self.__article_table.pop(article, None):
                self.free_reserved_space(len(data))
            elif article.art_id:
                sabnzbd.filesystem.remove_data(article.art_id, article.nzf.nzo.admin_path)

    def __flush_article_to_disk(self, article: Article, data: bytearray):
        # Save data, but don't complain when destination folder is missing
        # because this flush may come after completion of the NZO.
        # Direct write to destination if cache is being used
        if self.__direct_write and sabnzbd.Assembler.assemble_article(article, data):
            with article.nzf.nzo.lock:
                article.nzf.nzo.saved_articles.discard(article)
            return

        # Fallback to disk cache
        sabnzbd.filesystem.save_data(
            data, article.get_art_id(), article.nzf.nzo.admin_path, do_pickle=False, silent=True
        )
