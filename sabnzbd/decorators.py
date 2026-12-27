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

##############################################################################
# Decorators
##############################################################################
# threading.Lock and RLock are factory functions, not classes, so `|` union syntax fails at runtime
# This import makes all annotations lazy strings
from __future__ import annotations

import time
import functools
from typing import Callable
from threading import Lock, RLock, Condition

# All operations that modify the queue need to happen in a lock
# Also used when importing NZBs to prevent IO-race conditions
# Names of wrapper-functions should be the same in misc.caller_name
# The NzbQueueLocker both locks and notifies the Downloader
NZBQUEUE_LOCK = RLock()
DOWNLOADER_CV = Condition(NZBQUEUE_LOCK)

# All operations that modify downloader state need to be locked
DOWNLOADER_LOCK = RLock()


def synchronized(lock: Lock | RLock | Condition | None = None):
    """Hold the supplied lock, or otherwise the `lock` attribute of the object, during the call"""

    def wrap(func: Callable):
        @functools.wraps(func)
        def call_func(*args, **kw):
            lock_obj = lock or args[0].lock

            # Using try/finally is ~25% faster than "with lock"
            lock_obj.acquire()
            try:
                return func(*args, **kw)
            finally:
                lock_obj.release()

        return call_func

    return wrap


def NzbQueueLocker(func: Callable):
    @functools.wraps(func)
    def call_func(*args, **kw):
        DOWNLOADER_CV.acquire()
        try:
            return func(*args, **kw)
        finally:
            DOWNLOADER_CV.notify_all()
            DOWNLOADER_CV.release()

    return call_func


def conditional_cache(cache_time: int):
    """
    A decorator that caches function results for a specified time, but only if the result is not empty.
    Empty results (None, empty collections, empty strings, False, 0) are not cached.
    If a keyword argument of `force=True` is used, the cached result is ignored and replaced.
    Calls with unhashable arguments (such as list) are not cached.

    :param cache_time: Time in seconds to cache non-empty results
    """

    def decorator(func: Callable):
        cache = {}

        @functools.wraps(func)
        def wrapper(*args, force: bool = False, **kwargs):
            current_time = time.monotonic()
            try:
                key = functools._make_key(args, kwargs, typed=False)
                entry = cache.get(key)
            except TypeError:
                return func(*args, **kwargs)

            if entry and not force and current_time < entry[1]:
                return entry[0]

            if result := func(*args, **kwargs):
                cache[key] = (result, current_time + cache_time)
            else:
                cache.pop(key, None)
            return result

        return wrapper

    return decorator
