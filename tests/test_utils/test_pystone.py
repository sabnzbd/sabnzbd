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
tests.test_utils.test_pystone - Testing SABnzbd pystone
"""

from unittest import mock

from sabnzbd.utils.pystone import pystones


class TestPystone:
    def test_pystone(self):
        with mock.patch("sabnzbd.utils.pystone.perf_counter", side_effect=[0, 1, 1, 3]):
            # Each loop of the benchmark is a stone, without the time of the empty loop
            assert pystones(1000) == (1, 1000)
