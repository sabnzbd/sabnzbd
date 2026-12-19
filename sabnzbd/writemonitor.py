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
sabnzbd.writemonitor - whether the download directory keeps up with scattered writes
"""

import logging
import threading
import time
from collections import deque
from typing import Optional

import sabctools

import sabnzbd
from sabnzbd.constants import MEBI
from sabnzbd.decorators import synchronized
from sabnzbd.filesystem import is_rotational

# Seconds between readings of the write counters
SAMPLE_INTERVAL = 2.0
# Minimum reading to go into the rate estimate, which needs volume
MIN_RATE_BYTES = 4 * MEBI
# Seconds of writes the rate estimate is averaged over. Long enough to span both a
# burst the page cache absorbed and the stall that follows it.
WRITE_RATE_WINDOW = 30.0


class WriteMonitor:
    """Whether to stream to the download directory, and how fast it drains writes"""

    def __init__(self):
        self.lock = threading.RLock()
        self.path: str = ""
        self.allow_direct_decode = False
        self.hint: Optional[bool] = None
        # Bytes per second the destination actually drained, over WRITE_RATE_WINDOW.
        # Zero until measured, which a real reading can never be.
        self.throughput: float = 0.0
        self.window: deque[tuple[int, float]] = deque()
        self.sampled_at = 0.0
        self.reset()

    @synchronized()
    def reset(self):
        """Start again for the download directory, reading the hint but measuring nothing"""
        self.path = sabnzbd.cfg.download_dir.get_path()
        self.hint = is_rotational(self.path)
        self.allow_direct_decode = not self.hint
        # Take what has been written since the last sample and drop it
        sabctools.write_stats(reset=True)
        # So the next sample measures from here, not from whenever the process started
        self.sampled_at = time.monotonic()
        logging.info(
            "Storage profile for %s: %s -> %s",
            self.path,
            {True: "rotational", False: "non-rotational", None: "unknown"}[self.hint],
            "articles written as they arrive" if self.allow_direct_decode else "articles held in the cache",
        )

    @synchronized()
    def sample(self):
        """Look at what has been written since last time"""
        now = time.monotonic()
        if (elapsed := now - self.sampled_at) < SAMPLE_INTERVAL:
            return
        self.sampled_at = now

        if (written := sabctools.write_stats(reset=True)["bytes"]) >= MIN_RATE_BYTES:
            # Over the wall clock, not over the time spent inside write()
            self.record_rate(written, elapsed)

    def record_rate(self, written: int, elapsed: float):
        """Fold a reading into the windowed rate"""
        self.window.append((written, elapsed))
        span = sum(seconds for _, seconds in self.window)
        while len(self.window) > 1 and span > WRITE_RATE_WINDOW:
            span -= self.window.popleft()[1]
        self.throughput = sum(size for size, _ in self.window) / span

    @synchronized()
    def forget_rate(self):
        """Drop what the destination was measured to drain"""
        self.throughput = 0.0
        self.window.clear()
