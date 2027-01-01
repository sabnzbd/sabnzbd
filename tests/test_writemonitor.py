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
tests.test_writemonitor - Testing functions in writemonitor.py
"""

from unittest import mock

import pytest

import sabnzbd
from sabnzbd.constants import MEBI
from sabnzbd.writemonitor import SAMPLE_INTERVAL, WriteMonitor


class TestWriteMonitor:
    @pytest.fixture
    def clock(self):
        clock = mock.Mock(return_value=1000.0)
        with mock.patch("sabnzbd.writemonitor.time.monotonic", clock):
            yield clock

    @staticmethod
    def monitor(rotational):
        with (
            mock.patch.object(sabnzbd.cfg.download_dir, "get_path", return_value="/downloads"),
            mock.patch("sabnzbd.writemonitor.is_rotational", return_value=rotational),
            mock.patch("sabnzbd.writemonitor.sabctools.write_stats"),
        ):
            return WriteMonitor()

    @staticmethod
    def sample(monitor, clock, written, elapsed=SAMPLE_INTERVAL):
        clock.return_value += elapsed
        with mock.patch("sabnzbd.writemonitor.sabctools.write_stats", return_value={"bytes": written}):
            monitor.sample()

    def test_only_a_rotational_disk_holds_articles_in_the_cache(self, clock):
        """Slow writes do not change it"""
        for rotational, direct_decode in ((True, False), (False, True), (None, True)):
            monitor = self.monitor(rotational)
            for _ in range(20):
                self.sample(monitor, clock, 4 * MEBI)
            assert monitor.allow_direct_decode is direct_decode, rotational
            # Exactly enough was written to tell
            assert monitor.throughput == 4 * MEBI / SAMPLE_INTERVAL

    def test_throughput(self, clock):
        monitor = self.monitor(False)
        self.sample(monitor, clock, 40 * MEBI)
        assert monitor.throughput == 20 * MEBI

        # Too soon after the last sample, or too little written to tell
        self.sample(monitor, clock, 400 * MEBI, elapsed=1.0)
        self.sample(monitor, clock, 1 * MEBI)
        assert monitor.throughput == 20 * MEBI

        # Only the last 30 seconds count
        for _ in range(15):
            self.sample(monitor, clock, 8 * MEBI)
        assert monitor.throughput == 4 * MEBI

        monitor.forget_rate()
        assert monitor.throughput == 0
