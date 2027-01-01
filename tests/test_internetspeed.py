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
tests.test_internetspeed - Testing SABnzbd internetspeed
"""

import socket

import pytest

import sabnzbd.cfg as cfg
from sabnzbd.internetspeed import internetspeed


class TestInternetSpeed:
    def test_internet_speed(self, monkeypatch):
        """Needs the internet"""
        monkeypatch.setattr("sabnzbd.internetspeed.TIME_LIMIT", 1)
        # In MB/s, anything faster is another unit
        assert 0 < internetspeed() < 10_000

    @pytest.mark.parametrize(
        "ipv6_staging, speeds, expected",
        [
            (False, {socket.AF_UNSPEC: 12.346}, 12.35),
            # The fastest of the two
            (True, {socket.AF_INET: 30.04, socket.AF_INET6: 20.0}, 30.0),
            (True, {socket.AF_INET: 20.0, socket.AF_INET6: 30.04}, 30.0),
            (True, {socket.AF_INET: 0.0, socket.AF_INET6: 12.34}, 12.3),
            (True, {socket.AF_INET: 0.0, socket.AF_INET6: 0.0}, 0.0),
        ],
    )
    def test_ipv6_staging(self, monkeypatch, ipv6_staging, speeds, expected):
        cfg.ipv6_staging.set(ipv6_staging)
        monkeypatch.setattr(
            "sabnzbd.internetspeed.internetspeed_interal", lambda family=socket.AF_UNSPEC: speeds[family]
        )
        assert internetspeed() == expected
