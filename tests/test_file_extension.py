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
Testing SABnzbd correct extension functionality module
"""

import os

import pytest

import sabnzbd.utils.file_extension as file_extension
from tests.testhelper import SAB_DATA_DIR


class Test_File_Extension:
    def test_has_popular_extension(self):
        assert file_extension.has_popular_extension("blabla/blabla.mkv")
        assert file_extension.has_popular_extension("blabla/blabla.srt")
        assert file_extension.has_popular_extension("djjddj/aaaaa.epub")
        assert file_extension.has_popular_extension("test/testing.r01")
        assert file_extension.has_popular_extension("test/testing.s91")
        assert not file_extension.has_popular_extension("test/testing")
        assert not file_extension.has_popular_extension("test/testing.rar01")
        assert not file_extension.has_popular_extension("98ads098f098fa.a0ds98f098asdf")
        assert not file_extension.has_popular_extension("blabla/blabla.yyy")

    # user defined ext_rename_ignore
    @pytest.mark.config({"ext_rename_ignore": "xxx, yyy, zzz"})
    def test_ext_rename_ignore(self):
        assert file_extension.has_popular_extension("blabla/blabla.yyy")

    def test_what_is_most_likely_extension(self):
        # These are real-content files, where the contents determine the extension
        for filename, extension in (
            ("apeeengeee", ".png"),
            ("somepeedeef", ".pdf"),
            ("my_matroska", ".mkv"),
            ("sometxtfile", ".txt"),
            ("some_nzb_file", ".nzb"),
        ):
            path = os.path.join(SAB_DATA_DIR, "test_file_extension", filename)
            assert file_extension.what_is_most_likely_extension(path) == extension, filename

    def test_what_is_most_likely_extension_prefers_popular(self, monkeypatch):
        binary_file = os.path.join(SAB_DATA_DIR, "test_file_extension", "apeeengeee")
        for possible, expected in (([".weird", ".mkv"], ".mkv"), ([".weird", ".odd"], ".weird"), ([], "")):
            monkeypatch.setattr(file_extension, "all_possible_extensions", lambda _: possible)
            assert file_extension.what_is_most_likely_extension(binary_file) == expected, possible
