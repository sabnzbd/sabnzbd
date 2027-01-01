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
tests.test_utils.test_diskspeed - Testing SABnzbd diskspeed
"""

from unittest import mock

from sabnzbd.utils.diskspeed import diskspeedmeasure


class TestDiskSpeed:
    """test sabnzbd.utils.diskspeed"""

    def test_disk_speed(self, tmp_path):
        """Test the normal use case: writable directory"""
        assert diskspeedmeasure(str(tmp_path)) > 0.0
        # Make sure the test-file was cleaned up after the test
        assert list(tmp_path.iterdir()) == []

    def test_disk_full(self, tmp_path):
        with mock.patch("os.write", side_effect=OSError("No space left on device")) as write:
            assert diskspeedmeasure(str(tmp_path)) == 0
        write.assert_called_once()
        assert list(tmp_path.iterdir()) == []

    def test_not_writable(self, tmp_path):
        """A folder that does not exist or a file should result in 0"""
        file = tmp_path / "file"
        file.touch()
        assert diskspeedmeasure(str(tmp_path / "missing")) == 0
        assert diskspeedmeasure(str(file)) == 0
