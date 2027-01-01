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
tests.test_cert_gen - Testing Certificate generation
"""

import datetime

from sabnzbd.utils.certgen import generate_key, generate_local_cert


class TestCertGen:
    def test_generate_key(self, tmp_path):
        assert generate_key(output_file=str(tmp_path / "default.pem")).key_size == 2048
        assert generate_key(key_size=1024, output_file=str(tmp_path / "custom.pem")).key_size == 1024

    def test_generate_local_cert(self, tmp_path):
        # The resulting files are tested in test_misc, together with the key
        cert = generate_local_cert(
            generate_key(output_file=str(tmp_path / "key.pem")), days_valid=10, output_file=str(tmp_path / "cert.pem")
        )
        now = datetime.datetime.now(datetime.UTC)
        assert cert.not_valid_before_utc <= now
        assert datetime.timedelta(days=9) < cert.not_valid_after_utc - now <= datetime.timedelta(days=10)
