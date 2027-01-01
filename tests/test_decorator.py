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
tests.test_decorator - Testing decorators in decorators.py
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import pytest

from sabnzbd.decorators import DOWNLOADER_CV, NzbQueueLocker, conditional_cache, synchronized


def is_free(lock) -> bool:
    """Whether another thread can take the lock"""

    def take():
        if acquired := lock.acquire(blocking=False):
            lock.release()
        return acquired

    with ThreadPoolExecutor(1) as pool:
        return pool.submit(take).result()


class TestSynchronized:
    def test_synchronized(self):
        lock = threading.RLock()

        @synchronized(lock)
        def divide(a, b):
            assert not is_free(lock)
            return a / b

        assert divide(10, b=2) == 5
        assert is_free(lock)
        with pytest.raises(ZeroDivisionError):
            divide(10, b=0)
        assert is_free(lock)

    def test_synchronized_interrupted_acquire(self):
        """Test that a lock that was never acquired is not released, which would hide the original error"""
        lock = mock.Mock()
        lock.acquire.side_effect = KeyboardInterrupt

        @synchronized(lock)
        def test_func():
            pytest.fail("Should not run without the lock")

        with pytest.raises(KeyboardInterrupt):
            test_func()
        lock.release.assert_not_called()


def test_nzbqueue_locker():
    """Changes to the queue are locked, and wake up the Downloader"""
    waiting = threading.Event()

    def wait_as_downloader():
        with DOWNLOADER_CV:
            waiting.set()
            return DOWNLOADER_CV.wait(timeout=5)

    @NzbQueueLocker
    def divide(a, b):
        assert not is_free(DOWNLOADER_CV)
        return a / b

    with ThreadPoolExecutor(1) as pool:
        for b in (2, 0):
            waiting.clear()
            notified = pool.submit(wait_as_downloader)
            assert waiting.wait(5)
            if b:
                assert divide(10, b=b) == 5
            else:
                with pytest.raises(ZeroDivisionError):
                    divide(10, b=b)
            assert notified.result(), b
            assert is_free(DOWNLOADER_CV)


class TestConditionalCache:
    def test_conditional_cache_only_keeps_results(self):
        """Empty results are not cached"""
        for result, calls in (("result", 1), (None, 2), ([], 2), ({}, 2), ("", 2), (0, 2), (False, 2)):
            func = mock.Mock(return_value=result)
            cached = conditional_cache(cache_time=60)(func)
            assert cached() == cached() == result
            assert func.call_count == calls, result

    def test_conditional_cache_time_expiration(self):
        func = mock.Mock(return_value="result")
        cached = conditional_cache(cache_time=60)(func)
        for now, calls in ((1000, 1), (1059, 1), (1061, 2), (1120, 2)):
            with mock.patch("time.monotonic", return_value=now):
                assert cached() == "result"
            assert func.call_count == calls, now

    def test_conditional_cache_different_arguments(self):
        """Each combination of arguments has its own result"""
        cached = conditional_cache(cache_time=60)(func := mock.Mock(side_effect=range(1, 10)))
        calls = (((1, 2), {}), ((1, 3), {}), ((), {"a": 1}), ((), {"a": 2}), ((1,), {"a": 1}), ((1,), {"a": 2}))
        for _ in range(2):
            assert [cached(*args, **kwargs) for args, kwargs in calls] == [1, 2, 3, 4, 5, 6]
        assert func.call_count == 6

    def test_conditional_cache_unhashable_arguments(self):
        """Test conditional_cache with unhashable arguments"""
        call_count = 0

        @conditional_cache(cache_time=1)
        def test_func(hashable, unhashable):
            nonlocal call_count
            call_count += 1
            return f"hashable:{hashable}_unhashable:{len(unhashable)}"

        # Call with unhashable argument (list)
        result1 = test_func("test", [1, 2, 3])
        assert call_count == 1

        # Call again with same unhashable argument - should not cache
        result2 = test_func("test", [1, 2, 3])
        assert call_count == 2
        assert result1 == result2

    def test_conditional_cache_force(self):
        """A forced call replaces the cached result"""
        results = ["first", "second"]

        @conditional_cache(cache_time=60)
        def test_func():
            return results.pop(0)

        assert test_func() == test_func() == "first"
        assert test_func(force=True) == test_func() == "second"

    def test_conditional_cache_force_empty_result(self):
        """Test that a forced call with an empty result drops the previously cached result"""
        results = ["first", None, "second"]

        @conditional_cache(cache_time=5)
        def test_func():
            return results.pop(0)

        assert test_func() == "first"
        assert test_func(force=True) is None
        assert test_func() == "second"

    def test_conditional_cache_system_clock_change(self):
        """Test that changing the system clock does not expire or extend cached results"""
        call_count = 0

        @conditional_cache(cache_time=5)
        def test_func():
            nonlocal call_count
            call_count += 1
            return "result"

        test_func()
        with mock.patch("time.time", return_value=time.time() + 3600):
            test_func()
        assert call_count == 1
