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
tests.test_dirscanner - Testing functions in dirscanner.py
"""

import os

import pytest

import sabnzbd
import sabnzbd.dirscanner
from sabnzbd.constants import AddNzbFileResult
from tests.testhelper import run_async


class TestDirScanner:
    @pytest.fixture(autouse=True)
    def setup_scanner(self, tmp_path, mocker):
        self.folder = tmp_path
        self.add_result = AddNzbFileResult.ERROR
        self.added = []
        # Called every time the scanner waits for a file to be stable
        self.while_waiting = lambda: None

        def add_nzbfile(path, catdir, keep):
            assert keep is False
            self.added.append((os.path.relpath(path, tmp_path), catdir))
            return self.add_result, []

        async def sleep(seconds):
            if seconds:
                self.while_waiting()

        mocker.patch("sabnzbd.nzbparser.add_nzbfile", side_effect=add_nzbfile)
        mocker.patch("asyncio.sleep", sleep)
        self.scanner = sabnzbd.dirscanner.DirScanner()
        yield
        self.scanner.loop.close()

    def scan(self, *files: str) -> list[tuple[str, str | None]]:
        """Create the files and scan, returns the path and category of what was added by this scan"""
        for file in files:
            path = self.folder / file
            path.parent.mkdir(exist_ok=True)
            path.write_text("data")
        self.added.clear()
        run_async(self.scanner.scan_async(str(self.folder)))
        return sorted(self.added)

    def test_valid_files(self):
        valid = ["file.7z", "file.bz2", "file.gz", "file.nzb", "file.rar", "file.zip"]
        for file in valid:
            (self.folder / f"empty_{file}").touch()
        assert self.scan(*valid, "file.doc", "filenzb") == [(file, None) for file in valid]

    def test_category_folders(self):
        in_category = os.path.join("TV", "file.nzb")
        assert self.scan(in_category, "other/file.nzb", "tv.show/file.nzb") == [(in_category, "TV")]

    def test_file_still_being_written(self):
        file = self.folder / "file.nzb"
        self.while_waiting = lambda: file.write_text(file.read_text() + "more")
        assert self.scan("file.nzb") == []
        self.while_waiting = lambda: None
        assert self.scan() == [("file.nzb", None)]

    def test_paused(self, monkeypatch):
        monkeypatch.setattr(sabnzbd, "PAUSED_ALL", True)
        assert self.scan("file.nzb") == []
        monkeypatch.setattr(sabnzbd, "PAUSED_ALL", False)
        assert self.scan() == [("file.nzb", None)]

    def test_failed_files(self):
        """Files that could not be added are left alone, until they are replaced or changed"""
        file = self.folder / "file.nzb"
        for result in (AddNzbFileResult.ERROR, AddNzbFileResult.RETRY, AddNzbFileResult.NO_FILES_FOUND):
            self.add_result = result
            for _ in range(2):
                assert self.scan("file.nzb") == [("file.nzb", None)], result
                assert self.scan() == [], result
                file.unlink()
                assert self.scan() == [], result

            self.scan("file.nzb")
            file.write_text("changed")
            assert self.scan() == [("file.nzb", None)], result
            file.unlink()
            self.scan()

    def test_added_file_that_cannot_be_deleted(self):
        self.add_result = AddNzbFileResult.OK
        assert self.scan("file.nzb") == [("file.nzb", None)]
        assert self.scan() == []
