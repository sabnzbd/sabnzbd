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
tests.test_functional_downloads - Test the downloading flow
"""

import filecmp
import os
import shutil
import sys
import pytest

import sabnzbd.filesystem as filesystem
from sabnzbd.constants import Status
from tests.testhelper import SAB_DATA_DIR, DownloadFlowBasics, get_api_result, wait_for


class TestDownloadFlow(DownloadFlowBasics):
    def test_download_basic_rar5(self):
        self.download_nzb("basic_rar5", ["My_Test_Download.bin"])

    def test_download_zip(self):
        self.download_nzb("test_zip", ["My_Test_Download.bin"])

    def test_download_7zip(self):
        self.download_nzb("test_7zip", ["My_Test_Download.bin"])

    @pytest.mark.skipif(sys.version_info < (3, 12), reason="tarfile extraction filter requires Python 3.12 or later")
    def test_download_tar(self):
        self.download_nzb("test_tar", ["My_Test_Download.bin"])

    def test_download_passworded(self):
        self.download_nzb("test_passworded{{secret}}", ["My_Test_Download.bin"])

    def test_download_unicode_made_on_windows(self):
        self.download_nzb("test_win_unicode", ["Frènch_German_Demö.bin"])

    def test_download_fully_obfuscated(self):
        # This is also covered by a unit test but added to test full flow
        self.download_nzb("obfuscated_single_rar_set", ["My_Test_Download.bin"])

    def test_download_unicode_rar(self):
        self.download_nzb("unicode_rar", ["我喜欢编程_My_Test_Download.bin"])


class TestRetryAbortedJob(DownloadFlowBasics):
    """Retry of a job that was aborted during the download, as it lost too many articles"""

    ARTICLE_SIZE = 10000
    # More bytes than the two par2 volumes hold
    LOST_ARTICLES = range(5, 53, 4)

    def _create_nzb(self, files: list[str], lost_folder: str, nzb_path: str):
        """The lost articles of the first file refer to a file in lost_folder, which does not exist yet"""
        with open(nzb_path, "w", encoding="utf-8") as nzb:
            nzb.write('<?xml version="1.0" encoding="UTF-8"?>\n<nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">\n')
            for path in files:
                name, size = os.path.basename(path), os.path.getsize(path)
                nzb.write(f'<file poster="SABNews" date="1700000000" subject="&quot;{name}&quot;">\n')
                nzb.write("<groups><group>alt.binaries.test</group></groups>\n<segments>\n")
                for part, start in enumerate(range(0, size, self.ARTICLE_SIZE)):
                    lost = path == files[0] and part in self.LOST_ARTICLES
                    source = os.path.join(lost_folder, name) if lost else path
                    length = min(self.ARTICLE_SIZE, size - start)
                    nzb.write(
                        f'<segment number="{part + 1}" bytes="{length}">'
                        f"file={source}|part={part + 1}|start={start}|size={length}</segment>\n"
                    )
                nzb.write("</segments>\n</file>\n")
            nzb.write("</nzb>\n")

    @staticmethod
    def _wait_for_history(nzo_id: str) -> dict:
        def finished_job():
            slots = get_api_result("history", extra_arguments={"nzo_ids": nzo_id})["history"]["slots"]
            for slot in slots:
                # The storage is only filled in once post-processing has finished
                if slot["status"] == Status.FAILED or (slot["status"] == Status.COMPLETED and slot["storage"]):
                    return slot

        return wait_for(finished_job, timeout=30, err_msg="Job did not finish")

    @pytest.mark.parametrize("available", [True, False])
    @pytest.mark.parametrize("par2", [True, False])
    def test_retry_aborted_job(self, tmp_path, par2, available):
        self.is_server_configured()

        # The file this par2 set describes, which is only there in parts
        data_dir = os.path.join(SAB_DATA_DIR, "par2repair", "filejoin")
        data_file = str(tmp_path / "par2test.bin")
        with open(data_file, "wb") as joined:
            for part in range(1, 12):
                with open(os.path.join(data_dir, "par2test.bin.%03d" % part), "rb") as split_file:
                    joined.write(split_file.read())
        files = [data_file]
        if par2:
            files += [os.path.join(data_dir, "par2test.bin%s.par2" % suffix) for suffix in ("", ".vol0+1", ".vol1+1")]
        lost_folder = tmp_path / "lost"
        nzb_path = str(tmp_path / ("retry_aborted_%s_%s.nzb" % (par2, available)))
        self._create_nzb(files, str(lost_folder), nzb_path)

        job = get_api_result("addlocalfile", extra_arguments={"name": nzb_path, "pp": 3})
        history = self._wait_for_history(job["nzo_ids"][0])
        assert history["status"] == Status.FAILED
        assert "Aborted, cannot be completed" in history["fail_message"]

        if available:
            lost_folder.mkdir()
            shutil.copy(data_file, lost_folder)

        # The history already shows the job just before it can be retried
        retry = wait_for(
            lambda: get_api_result("retry", extra_arguments={"value": history["nzo_id"]}).get("nzo_id"),
            timeout=10,
            err_msg="Job could not be retried",
        )
        history = self._wait_for_history(retry)
        if not available:
            assert history["status"] == Status.FAILED
            return

        assert history["status"] == Status.COMPLETED, history["fail_message"]
        storage = history["storage"]
        completed_files = [storage] if os.path.isfile(storage) else filesystem.globber_full(storage, "*")
        assert len(completed_files) == 1
        assert filecmp.cmp(completed_files[0], data_file, shallow=False)
