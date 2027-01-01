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
tests.test_newsunpack - Tests of various functions in newspack
"""

import datetime
import glob
import io
import json
import os
import os.path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import unicodedata
import zlib
from pathlib import Path
from unittest import mock

import pytest
import rars
import sabctools

import sabnzbd
import sabnzbd.cfg as cfg
import sabnzbd.newsunpack as newsunpack
import sabnzbd.par2repair as par2repair
from sabnzbd.constants import JOB_ADMIN, Status
from sabnzbd.par2file import FilePar2Info
from tests.testhelper import SAB_CACHE_DIR, create_file, make_mock_nzo, needs_symlinks
from sabnzbd.filesystem import long_path, build_filelists, create_all_dirs, listdir_full, clip_path, is_sevenfile


@pytest.fixture(autouse=True)
def _isolate_newsunpack_globals(monkeypatch):
    """Snapshot the module globals that these tests mutate so they can't leak into other
    tests/modules on the same pytest-xdist worker"""
    for name in (
        "NICE_COMMAND",
        "IONICE_COMMAND",
        "SEVENZIP_COMMAND",
    ):
        monkeypatch.setattr(newsunpack, name, getattr(newsunpack, name))
    # PostProcessor is unset by default; raising=False lets monkeypatch delete it on teardown
    monkeypatch.setattr(sabnzbd, "PostProcessor", getattr(sabnzbd, "PostProcessor", None), raising=False)
    yield


class TestNewsUnpackFunctions:
    def test_is_sfv_file(self):
        assert newsunpack.is_sfv_file("tests/data/good_sfv_unicode.sfv")
        assert newsunpack.is_sfv_file("tests/data/one_line.sfv")
        assert not newsunpack.is_sfv_file("tests/data/only_comments.sfv")
        assert not newsunpack.is_sfv_file("tests/data/random.bin")

    @needs_symlinks
    def test_file_join_refuses_a_link_as_target(self, tmp_path):
        """A dangling link left behind by another extractor is not a free name, so joining
        must not write the result through it"""
        base = str(tmp_path)
        download_path = os.path.join(base, "job")
        workdir_complete = os.path.join(base, "complete")
        os.mkdir(download_path)
        os.mkdir(workdir_complete)
        outside = os.path.join(base, "outside.bin")

        joinables = []
        for num in (1, 2):
            joinable = os.path.join(download_path, "victim.%03d" % num)
            with open(joinable, "wb") as part:
                part.write(b"part%d" % num)
            joinables.append(joinable)
        # The link sits where the joined file is written, not next to the parts
        os.symlink(os.path.join("..", "outside.bin"), os.path.join(workdir_complete, "victim"))

        nzo = make_mock_nzo(download_path=download_path)

        failed, newfiles = newsunpack.file_join(nzo, workdir_complete, joinables)

        assert not os.path.exists(outside), "written through the link to %s" % outside
        assert failed
        assert not newfiles

    @needs_symlinks
    def test_file_join_refuses_a_link_in_a_parent(self, tmp_path):
        """A linked directory on the way to the joined name redirects the append"""
        base = str(tmp_path)
        download_path = os.path.join(base, "job")
        workdir_complete = os.path.join(base, "complete")
        outside = os.path.join(base, "outside")
        os.makedirs(os.path.join(download_path, "sub"))
        os.makedirs(workdir_complete)
        os.makedirs(outside)
        os.symlink(outside, os.path.join(workdir_complete, "sub"))

        joinables = []
        for num in (1, 2):
            joinable = os.path.join(download_path, "sub", "victim.%03d" % num)
            with open(joinable, "wb") as part:
                part.write(b"part%d" % num)
            joinables.append(joinable)

        nzo = make_mock_nzo(download_path=download_path)

        failed, newfiles = newsunpack.file_join(nzo, workdir_complete, joinables)

        assert not os.listdir(outside), "joined through the link into %s" % outside
        assert failed
        assert not newfiles

    def test_file_join(self, tmp_path):
        # Not in the order of their numbers
        parts = [str(tmp_path / ("v.%03d" % num)) for num in (11, 2, 1, 3, 4, 5, 6, 7, 8, 9, 10)]
        for part in parts:
            create_file(part, part[-3:].encode())
        complete_path = tmp_path / "complete"
        complete_path.mkdir()
        nzo = make_mock_nzo(download_path=str(tmp_path), delete=True)

        # One part is nothing to join
        assert newsunpack.file_join(nzo, str(complete_path), parts[:1]) == (False, [])
        assert newsunpack.file_join(nzo, str(complete_path), parts) == (False, [str(complete_path / "v")])
        assert (complete_path / "v").read_bytes() == b"001002003004005006007008009010011"
        assert os.listdir(tmp_path) == ["complete"]

        # The numbers of .ts files do not always have the same length
        parts = [create_file(str(tmp_path / ("v.%s.ts" % num)), num.encode()) for num in ("10", *"987654321")]
        assert newsunpack.file_join(nzo, str(complete_path), parts) == (False, [str(complete_path / "v.ts")])
        assert (complete_path / "v.ts").read_bytes() == b"12345678910"
        assert os.listdir(tmp_path) == ["complete"]

        parts = [create_file(str(tmp_path / name), b"x") for name in ("upper.1.TS", "upper.2.TS")]
        assert newsunpack.file_join(nzo, str(complete_path), parts) == (False, [str(complete_path / "upper.ts")])

    def test_file_join_without_delete(self, tmp_path):
        """The parts are kept, so a Retry can join them again"""
        for names, joined, again in (
            (["v.001", "v.002"], "v", "v_1"),
            (["v.1.ts", "v.2.ts"], "v.ts", "v_1.ts"),
        ):
            folder = tmp_path / joined
            complete_path = tmp_path / ("complete " + joined)
            complete_path.mkdir()
            parts = [create_file(str(folder / name), name.encode()) for name in names]
            content = "".join(names).encode()
            nzo = make_mock_nzo(download_path=str(folder), delete=False)
            for overwrite, expected in ((False, joined), (True, joined), (False, again)):
                sabnzbd.cfg.overwrite_files.set(overwrite)
                result = newsunpack.file_join(nzo, str(complete_path), parts)
                assert result == (False, [str(complete_path / expected)])
                assert (complete_path / expected).read_bytes() == content
                assert sorted(os.listdir(folder)) == names
            assert sorted(os.listdir(complete_path)) == sorted([joined, again])

    def test_file_join_already_joined_by_par2(self, tmp_path):
        parts = [tmp_path / "v.001", tmp_path / "v.002"]
        for path in (tmp_path / "v", *parts):
            path.write_bytes(b"x")
        nzo = make_mock_nzo(download_path=str(tmp_path), delete=True)
        assert newsunpack.file_join(nzo, str(tmp_path / "complete"), [str(part) for part in parts]) == (False, [])
        assert os.listdir(tmp_path) == ["v"]

    def test_file_join_incomplete_sequence(self, tmp_path):
        """The files are kept, so the job can be retried"""
        for names in (["v.001", "v.003"], ["v.002", "v.003"]):
            folder = tmp_path / names[0]
            parts = [create_file(str(folder / name), b"x") for name in names]
            nzo = make_mock_nzo(download_path=str(folder), delete=True)
            assert newsunpack.file_join(nzo, "", parts) == (True, []), names
            assert nzo.fail_msg == "File join of v failed"
            assert sorted(os.listdir(folder)) == names

    def test_unpacker_reports_every_failure(self, tmp_path):
        """Also if the next type of archive is unpacked without problems"""
        newsunpack.find_programs(".")
        with tarfile.open(tmp_path / "good.tar", "w") as tar:
            tar.add("tests/data/random.bin", "random.bin")
        parts = [create_file(str(tmp_path / name), b"x") for name in ("good.1.ts", "good.2.ts")]
        cases = [
            (["tests/data/basic_rar5/testfile.rar"], "testfile.bin"),
            (["tests/data/test_7zip/testfile.7z"], "My_Test_Download.bin"),
            (parts, "good.ts"),
        ]
        # Older versions of Python cannot unpack tar files safely
        if sys.version_info >= (3, 12):
            cases.append(([tmp_path / "good.tar"], "random.bin"))
        for archives, unpacked in cases:
            job = UnpackJob(tmp_path / unpacked, archives, delete=False, sub_directories=lambda: set())
            for name in ("v.001", "v.003"):
                create_file(os.path.join(job.download_path, name), b"x")
            error, _ = newsunpack.unpacker(job.nzo, job.complete_path, False)
            assert error, unpacked
            assert unpacked in os.listdir(job.complete_path)

    def test_unpacker_keeps_the_error_code_of_a_rar(self, tmp_path):
        """It is used for the automatic retry, also if something before and after the rar failed"""
        newsunpack.find_programs(".")
        archive = "tests/data/test_passworded{{secret}}/passworded-file.rar"
        job = UnpackJob(tmp_path, [archive], delete=False, password="wrong", sub_directories=lambda: set())
        for name in ("v.001", "v.003", "broken.7z"):
            create_file(os.path.join(job.download_path, name), b"x")
        assert newsunpack.unpacker(job.nzo, job.complete_path, False) == (2, [])

        # A Retry also looks at what was left in the complete folder
        job.nzo.reuse = True
        for name in ("v.001", "v.003"):
            create_file(os.path.join(job.complete_path, name), b"x")
        assert newsunpack.unpacker(job.nzo, job.complete_path, False) == (2, [])

    def test_build_filelists_finds_obfuscated_7zip(self, tmp_path):
        """A 7zip file without extension is only found by its signature"""
        assert not is_sevenfile(str(tmp_path / "missing"))
        obfuscated = str(tmp_path / "k5b6tqrnwofdpx75vv6k")
        shutil.copy("tests/data/test_7zip/testfile.7z", obfuscated)
        shutil.copy("tests/data/basic_rar5/testfile.rar", tmp_path / "x8f2nq0d")
        shutil.copy("tests/data/random.bin", tmp_path / "h3j9q2we")

        _, _, sevens, _, _ = build_filelists(str(tmp_path))
        assert sevens == [obfuscated]

        _, _, sevens, _, _ = build_filelists(str(tmp_path), check_signature=False)
        assert sevens == []

    @pytest.mark.config({"enable_recursive": False})
    @pytest.mark.parametrize(
        "archives",
        [
            pytest.param({"k5b6tqrnwofdpx75vv6k": {"one.bin": os.urandom(100)}}, id="obfuscated"),
            pytest.param(
                {"a8f2k.x1": {"one.bin": os.urandom(100)}, "a8f2k.x2": {"two.bin": os.urandom(100)}},
                id="only_extension_differs",
            ),
            pytest.param({"set.7z": {"one.bin": os.urandom(3000)}}, id="multi_volume"),
        ],
    )
    def test_unpacker_unpacks_7zip_sets(self, archives, tmp_path):
        download_path = str(tmp_path / "incomplete")
        complete_path = str(tmp_path / "complete")
        assert create_all_dirs(download_path)
        assert create_all_dirs(complete_path)

        newsunpack.find_programs(".")
        for archive, contents in archives.items():
            source_dir = tmp_path / f"source_{archive}"
            source_dir.mkdir()
            for name, data in contents.items():
                (source_dir / name).write_bytes(data)
            # Archives that do not fit in 1000 bytes become .7z.001, .7z.002, ...
            volume_size = ["-v1000b"] if archive.endswith(".7z") else []
            command = [newsunpack.SEVENZIP_COMMAND, "a", "-y", *volume_size, os.path.join(download_path, archive)]
            subprocess.run([*command, *contents], cwd=source_dir, check=True, capture_output=True)

        sabnzbd.PostProcessor = mock.Mock()
        nzo = make_mock_nzo(download_path=download_path, delete=True, sub_directories=mock.Mock(return_value=set()))

        error, newfiles = newsunpack.unpacker(nzo, complete_path, False)

        assert not error
        expected = {name: data for contents in archives.values() for name, data in contents.items()}
        assert sorted(newfiles) == sorted(os.path.join(complete_path, name) for name in expected)
        for name, data in expected.items():
            assert (tmp_path / "complete" / name).read_bytes() == data
        assert os.listdir(download_path) == []

    def test_unseven_deletes_the_archive_only_when_it_was_unpacked(self, tmp_path):
        newsunpack.find_programs(".")
        sabnzbd.PostProcessor = mock.Mock()
        (tmp_path / "sub").mkdir()
        (tmp_path / "sub" / "one.bin").write_bytes(b"one")
        archive = tmp_path / "locked.7z"
        create = [newsunpack.SEVENZIP_COMMAND, "a", "-y", "-psecret", str(archive), "sub"]
        subprocess.run(create, cwd=tmp_path, check=True, capture_output=True)

        # With one_folder the folder inside the archive is left out
        for passwords, one_folder, folder in (
            (["wrong", "other"], False, None),
            (["wrong", "secret"], False, "sub"),
            (["secret"], True, ""),
        ):
            case = "%s %s" % (passwords, one_folder)
            download_path = tmp_path / case / "incomplete"
            complete_path = tmp_path / case / "complete"
            download_path.mkdir(parents=True)
            complete_path.mkdir()
            shutil.copy(archive, download_path)
            nzo = make_mock_nzo(
                download_path=str(download_path), delete=True, encrypted=0, meta={"password": passwords}
            )

            failed, newfiles = newsunpack.unseven(
                nzo, str(complete_path), one_folder, [str(download_path / "locked.7z")]
            )

            assert failed is (folder is None), case
            if folder is not None:
                files = [Path(path) for path in newfiles if os.path.isfile(path)]
                assert [path.parent for path in files] == [complete_path / folder], case
                assert files[0].read_bytes() == b"one", case
                assert os.listdir(download_path) == [], case
            else:
                assert nzo.status == Status.FAILED, case
                assert os.listdir(download_path) == ["locked.7z"], case

    def test_sevenzip(self):
        newsunpack.find_programs(".")
        testzip = newsunpack.SevenZip("tests/data/test_7zip/testfile.7z")
        assert testzip.namelist() == ["My_Test_Download.bin"]
        # Basic check that we can get data from the 7zip
        assert len(testzip.open(testzip.namelist()[0]).read()) == 102400

        for path in ("tests/data/basic_rar5/testfile.rar", "tests/data/missing.7z"):
            with pytest.raises(TypeError):
                newsunpack.SevenZip(path)

    def test_sevenzip_special_names(self):
        # Names that 7zip could parse as switch, listfile or wildcard
        # Every file in the archive contains its own name
        newsunpack.find_programs(".")
        testzip = newsunpack.SevenZip("tests/data/test_7zip/special_names.7z")
        names = testzip.namelist()
        assert sorted(names) == ["*.nzb", "-ir!other.nzb", "?????.nzb", "@list.nzb", "normal.nzb", "other.nzb"]
        for name in names:
            assert testzip.open(name).read() == name.encode()


class TestPar2Parfiles:
    def test_volumes_a_retry_found_on_disk_are_used(self, tmp_path):
        for name in ("set.par2", "set.vol0+1.par2", "set.vol1+2.par2", "set.vol3+4.par2", "data.bin"):
            (tmp_path / name).write_bytes(b"x")
        found_on_disk = mock.Mock(filename="set.vol0+1.par2", completed=False, assembled=True)
        downloading = mock.Mock(filename="set.vol1+2.par2", completed=False, assembled=False)
        partial = mock.Mock(filename="set.vol3+4.par2", completed=False, assembled=False)
        nzo = make_mock_nzo(
            download_path=str(tmp_path), files=[downloading], extrapars={"set": [found_on_disk, partial]}
        )
        paths = par2repair.parfile_paths(nzo)
        assert sorted(os.path.basename(path) for path in paths) == ["set.par2", "set.vol0+1.par2"]


class TestPar2RepairFailures:
    def test_running_out_of_memory_fails_without_fetching_another_par2(self, tmp_path):
        nzo = make_mock_nzo(download_path=str(tmp_path), extrapars={"test": []})
        session = mock.Mock(last_error=None)
        session.open.return_value = sabctools.Par2Result.MEMORY_ERROR
        with (
            mock.patch.object(par2repair, "get_session", return_value=None),
            mock.patch.object(par2repair, "create_session", return_value=session),
        ):
            result = newsunpack.par2_verify_and_repair(str(tmp_path / "test.par2"), nzo, "test", [])
        assert result == (False, False, [], [])
        session.fail.assert_called_once_with(sabctools.Par2Result.MEMORY_ERROR)
        nzo.add_parfile.assert_not_called()

    def test_running_out_of_memory_says_so(self, tmp_path):
        nzo = make_mock_nzo(download_path=str(tmp_path))
        session = par2repair.RepairSession(nzo, "test", str(tmp_path / "t.par2"))
        session.repairer = mock.Mock(last_error=None)
        nzo.par2_sessions = {"test": session}
        session.fail(sabctools.Par2Result.MEMORY_ERROR)
        assert "Out of memory" in nzo.fail_msg
        assert nzo.status == Status.FAILED
        assert "test" not in nzo.par2_sessions

    def test_extra_par2_files_that_will_not_load_say_why(self, tmp_path):
        nzo = make_mock_nzo(download_path=str(tmp_path), extrapars={"test": []})
        session = mock.Mock()
        session.add_parfiles.side_effect = sabctools.Par2Error("could not read vol01")
        with mock.patch.object(par2repair, "get_session", return_value=session):
            result = newsunpack.par2_verify_and_repair(str(tmp_path / "test.par2"), nzo, "test", [])
        assert result == (False, False, [], [])
        assert "could not read vol01" in nzo.fail_msg
        assert nzo.status == Status.FAILED

    def test_a_rename_into_a_subdirectory_keeps_it(self, tmp_path):
        nzo = make_mock_nzo(download_path=str(tmp_path))
        session = par2repair.RepairSession(nzo, "test", str(tmp_path / "t.par2"))
        session.repairer = mock.Mock(
            renames={str(tmp_path / "abc.tmp"): str(tmp_path / "sub" / "x.rar")}, files=[], in_place_files=[]
        )
        session.repairer.repair.return_value = sabctools.Par2Result.SUCCESS
        session.repair()
        nzo.renamed_file.assert_called_once_with({os.path.join("sub", "x.rar"): "abc.tmp"})

    @pytest.mark.parametrize(
        "result, verified",
        [
            (sabctools.Par2Result.SUCCESS, True),
            (sabctools.Par2Result.REPAIR_POSSIBLE, True),
            (sabctools.Par2Result.REPAIR_NOT_POSSIBLE, True),
            (sabctools.Par2Result.FILE_IO_ERROR, False),
            (sabctools.Par2Result.MEMORY_ERROR, False),
        ],
    )
    def test_only_a_verify_that_ran_to_its_end_counts(self, tmp_path, result, verified):
        session = par2repair.RepairSession(make_mock_nzo(download_path=str(tmp_path)), "test", str(tmp_path / "t.par2"))
        session.repairer = mock.Mock()
        session.repairer.verify.return_value = result
        session.verify()
        assert session.verified is verified


class TestPar2Repair:
    @staticmethod
    def _run_par2repair(tmp_path, test_dir, nr_files, break_file=None, remove_file=None):
        """Repair a copy of test_dir, returns the nzo and what is left in the folder"""
        shutil.copytree(test_dir, tmp_path, dirs_exist_ok=True)
        (tmp_path / JOB_ADMIN).mkdir()
        if break_file:
            (tmp_path / break_file).write_bytes(bytes(10) + b"booh")
        if remove_file:
            (tmp_path / remove_file).unlink()

        parfiles = [mock.Mock(filename=path.name) for path in tmp_path.glob("*.par2")]
        nzo = make_mock_nzo(download_path=str(tmp_path), extrapars={"test": parfiles}, par2packs={"test": None})

        assert newsunpack.par2_repair(nzo=nzo, setname="test") == (False, True)

        # The time it took differs
        history = [
            (name, re.sub(r"\d+ sec(onds)?", "TIME", text))
            for name, text in (call.args for call in nzo.set_unpack_info.call_args_list)
        ]
        assert history == [
            ("Repair", "[test] Verified in TIME, repair is required"),
            ("Repair", "[test] Repaired in TIME"),
        ]
        actions = [call.args for call in nzo.set_action_line.call_args_list]
        for action in (
            ("Repair", "Quick Checking"),
            ("Repair", "Starting Repair"),
            ("Verifying", "01/%02d" % nr_files),
            ("Verifying", "%02d/%02d" % (nr_files, nr_files)),
            ("Repairing", " 0%"),
        ):
            assert action in actions, action
        assert any(action[0] == "Verifying repair" for action in actions)
        return nzo, sorted(os.listdir(tmp_path))

    def test_basic(self, tmp_path):
        nzo, dir_contents = self._run_par2repair(tmp_path, "tests/data/par2repair/basic", 6)
        assert dir_contents == ["__ADMIN__", "notarealfile.rar"] + ["par2test.part%d.rar" % nr for nr in range(1, 7)]
        # The two badly named files par2 did match are renamed to their real names
        nzo.renamed_file.assert_called_once_with(
            {"par2test.part3.rar": "foorbar.rar", "par2test.part4.rar": "stillrarbutnotagoodname.txt"}
        )

    def test_filejoin(self, tmp_path):
        for case, damage in (
            ("complete", {}),
            ("damaged", {"break_file": "par2test.bin.005", "remove_file": "par2test.bin.010"}),
        ):
            directory = tmp_path / case
            nzo, dir_contents = self._run_par2repair(directory, "tests/data/par2repair/filejoin", 1, **damage)
            # All joinable files are removed, and par2 joining them is not a rename
            assert dir_contents == ["__ADMIN__", "par2test.bin"], case
            nzo.renamed_file.assert_not_called()


class TestPar2RepairParfile:
    def test_a_par2_file_still_downloading_is_not_picked_first(self, tmp_path):
        pending = mock.Mock(filename="set.vol000+001.par2", completed=False)
        done = mock.Mock(filename="set.par2", completed=True)
        for nzf in (pending, done):
            (tmp_path / nzf.filename).write_bytes(b"")
        nzo = make_mock_nzo(download_path=str(tmp_path), extrapars={"set": [pending, done]})

        with (
            mock.patch.object(newsunpack, "quick_check_set", return_value=False),
            mock.patch.object(newsunpack, "build_filelists", return_value=([], [], [], [], [])),
            mock.patch.object(newsunpack, "par2_verify_and_repair", return_value=(False, False, [], [])) as repair,
        ):
            newsunpack.par2_repair(nzo, "set")

        assert repair.call_args.args[0] == str(tmp_path / "set.par2")


class TestPar2RepairResume:
    """The 'not enough recovery blocks, go and fetch more' path.

    The repairer is kept alive on the NzbObject between the two attempts, so the second
    one only loads the new par2 files and repairs - it must not verify again.
    """

    TEST_DIR = "tests/data/par2repair/basic"

    @pytest.fixture(autouse=True)
    def download_path(self, tmp_path):
        self.download_path = str(tmp_path)
        (tmp_path / JOB_ADMIN).mkdir()

    def _stage(self, with_volumes: bool):
        temp_test_dir = self.download_path
        for file in glob.glob(self.TEST_DIR + "/*"):
            name = os.path.basename(file)
            # Withhold everything carrying recovery blocks for the first attempt
            if not with_volumes and name.endswith(".par2") and name != "par2test.par2":
                continue
            shutil.copy(file, temp_test_dir)
        return temp_test_dir

    def _make_nzo(self, temp_test_dir):
        nzo = mock.Mock()
        nzo.download_path = temp_test_dir
        nzo.admin_path = os.path.join(temp_test_dir, JOB_ADMIN)
        nzo.fail_msg = ""
        nzo.extrapars = {"par2test": []}
        nzo.par2packs = {"par2test": None}
        nzo.par2_sessions = {}
        nzo.files = []
        nzo.finished_files = []
        nzo.get_extra_blocks.return_value = 5
        return nzo

    def test_resume_reuses_the_verification(self):
        temp_test_dir = self._stage(with_volumes=False)
        nzo = self._make_nzo(temp_test_dir)
        parfile = os.path.join(temp_test_dir, "par2test.par2")

        finished, readd, _, _ = newsunpack.par2_verify_and_repair(parfile, nzo, "par2test", [])

        # Nothing to repair with yet, so more blocks are requested
        assert not finished
        assert readd
        nzo.get_extra_blocks.assert_called()

        # The session survives, carrying the verification with it
        session = nzo.par2_sessions["par2test"]
        assert session.verified
        assert session.repairer.recovery_block_count == 0

        # The remaining par2 files arrive on disk, not in extrapars
        self._stage(with_volumes=True)
        assert not nzo.extrapars["par2test"]

        stages = []
        session.repairer.progress_callback = lambda stage, filename, percent: stages.append(stage)

        finished, readd, _, _ = newsunpack.par2_verify_and_repair(parfile, nzo, "par2test", [])

        assert finished
        assert not readd
        # The expensive part must not have been repeated
        assert "verifying" not in stages
        assert "repairing" in stages
        # And the session is released once the set is done
        assert not nzo.par2_sessions

    def test_par2_files_still_downloading_are_read_once_complete(self):
        temp_test_dir = self._stage(with_volumes=False)
        nzo = self._make_nzo(temp_test_dir)
        parfile = os.path.join(temp_test_dir, "par2test.par2")

        # Preallocated volumes holding only their first article so far
        pending = []
        for file in glob.glob(self.TEST_DIR + "/par2test.vol*.par2"):
            with open(file, "rb") as f:
                data = f.read()
            with open(os.path.join(temp_test_dir, os.path.basename(file)), "wb") as f:
                f.write(data[: len(data) // 2] + bytes(len(data) - len(data) // 2))
            nzf = mock.Mock(filename=os.path.basename(file), completed=False, assembled=False)
            pending.append(nzf)
        nzo.extrapars["par2test"] = pending

        finished, readd, _, _ = newsunpack.par2_verify_and_repair(parfile, nzo, "par2test", [])
        assert not finished
        assert readd
        assert nzo.par2_sessions["par2test"].repairer.recovery_block_count == 0

        self._stage(with_volumes=True)
        for nzf in pending:
            nzf.completed = True

        finished, readd, _, _ = newsunpack.par2_verify_and_repair(parfile, nzo, "par2test", [])
        assert finished
        assert not readd

    def test_resume_from_a_different_parfile_of_the_same_set(self):
        """par2_repair picks its parfile from extrapars, which shrinks as par2 files
        finish downloading, so a resumed attempt often starts from a different member
        of the set. That must reuse the session rather than verifying all over again.

        Asserted by counting sessions: a discarded session is replaced by a new one,
        which would quietly redo the verification.
        """
        temp_test_dir = self._stage(with_volumes=False)
        nzo = self._make_nzo(temp_test_dir)

        with mock.patch.object(par2repair, "create_session", wraps=par2repair.create_session) as create_session:
            finished, readd, _, _ = newsunpack.par2_verify_and_repair(
                os.path.join(temp_test_dir, "par2test.par2"), nzo, "par2test", []
            )
            assert not finished and readd
            assert create_session.call_count == 1
            assert nzo.par2_sessions["par2test"].verified

            self._stage(with_volumes=True)

            # Resume naming a volume file rather than the one we started from
            finished, readd, _, _ = newsunpack.par2_verify_and_repair(
                os.path.join(temp_test_dir, "par2test.vol1+2.par2"), nzo, "par2test", []
            )

            assert finished
            # Still one session: the first was reused, not thrown away
            assert create_session.call_count == 1

    def _stage_unsolvable(self):
        """Blocks 0 and 2 lost, which recovery blocks 0 and 21845 cannot rebuild together but 21846 can"""
        temp_test_dir = self.download_path
        for file in glob.glob("tests/data/par2repair/unsolvable/*"):
            if not file.endswith("vol21846+1.par2"):
                shutil.copy(file, temp_test_dir)

        datafile = os.path.join(temp_test_dir, "unsolvable.bin")
        with open(datafile, "rb") as f:
            original = f.read()
        with open(datafile, "wb") as f:
            f.write(bytes(64) + original[64:128] + bytes(64))

        nzo = self._make_nzo(temp_test_dir)
        nzo.extrapars = {"unsolvable": []}
        nzo.par2packs = {"unsolvable": None}
        return temp_test_dir, nzo, datafile, original

    def test_recovery_blocks_that_cannot_rebuild_the_missing_ones_fetch_a_spare(self):
        temp_test_dir, nzo, datafile, original = self._stage_unsolvable()
        parfile = os.path.join(temp_test_dir, "unsolvable.par2")

        finished, readd, _, _ = newsunpack.par2_verify_and_repair(parfile, nzo, "unsolvable", [])
        assert not finished
        assert readd
        nzo.get_extra_blocks.assert_called_with("unsolvable", 1)
        assert not nzo.par2_sessions["unsolvable"].verified

        shutil.copy("tests/data/par2repair/unsolvable/unsolvable.vol21846+1.par2", temp_test_dir)

        finished, readd, _, _ = newsunpack.par2_verify_and_repair(parfile, nzo, "unsolvable", [])
        assert finished
        assert not readd
        with open(datafile, "rb") as f:
            assert f.read() == original

    def test_recovery_blocks_that_cannot_rebuild_the_missing_ones_fail_without_a_spare(self):
        temp_test_dir, nzo, _, _ = self._stage_unsolvable()
        nzo.get_extra_blocks.return_value = 0

        finished, readd, _, _ = newsunpack.par2_verify_and_repair(
            os.path.join(temp_test_dir, "unsolvable.par2"), nzo, "unsolvable", []
        )
        assert not finished
        assert not readd
        assert nzo.status == Status.FAILED
        assert not nzo.par2_sessions

    def _stage_ranged(self, *volumes):
        """The 3 blocks of 64 bytes of the unsolvable set, written by six articles of 32 bytes
        of which the first and last failed, so blocks 0 and 2 are damaged at different offsets"""
        temp_test_dir = self.download_path
        for name in ("unsolvable.par2", *volumes):
            shutil.copy(os.path.join("tests/data/par2repair/unsolvable", name), temp_test_dir)

        datafile = os.path.join(temp_test_dir, "unsolvable.bin")
        with open("tests/data/par2repair/unsolvable/unsolvable.bin", "rb") as f:
            original = f.read()
        with open(datafile, "wb") as f:
            f.write(bytes(32) + original[32:160] + bytes(32))

        articles = []
        for begin in range(0, 192, 32):
            failed = begin in (0, 160)
            article = mock.Mock(data_begin=begin, data_size=32, decoded_size=32, on_disk=not failed, failed=failed)
            article.crc32 = None if failed else zlib.crc32(original[begin : begin + 32])
            article.block_size = article.block_crcs = None
            articles.append(article)
        nzf = mock.Mock(filename="unsolvable.bin", direct_written=True, decodetable=articles, crc32=None)

        nzo = self._make_nzo(temp_test_dir)
        nzo.extrapars = {"unsolvable": []}
        nzo.par2packs = {"unsolvable": None}
        nzo.finished_files = [nzf]
        nzo.par2_rewritten = set()
        return temp_test_dir, nzo, datafile, original

    def test_damaged_ranges_repair_with_fewer_recovery_blocks(self):
        temp_test_dir, nzo, datafile, original = self._stage_ranged("unsolvable.vol0+1.par2")

        with mock.patch.object(cfg.par2_quick_verify, "get", return_value=True):
            finished, readd, _, _ = newsunpack.par2_verify_and_repair(
                os.path.join(temp_test_dir, "unsolvable.par2"), nzo, "unsolvable", []
            )
        assert finished
        assert not readd
        nzo.get_extra_blocks.assert_not_called()
        with open(datafile, "rb") as f:
            assert f.read() == original

    def test_damage_the_ranges_leave_out_is_repaired_from_whole_blocks(self):
        temp_test_dir, nzo, datafile, original = self._stage_ranged("unsolvable.vol0+1.par2")
        # Inside an article that passed its check, in a block the ranges describe
        with open(datafile, "r+b") as f:
            f.seek(40)
            f.write(b"\xff")
        parfile = os.path.join(temp_test_dir, "unsolvable.par2")

        with mock.patch.object(cfg.par2_quick_verify, "get", return_value=True):
            finished, readd, _, _ = newsunpack.par2_verify_and_repair(parfile, nzo, "unsolvable", [])
            # Blocks 0 and 2 rebuilt whole need a second recovery block
            assert not finished
            assert readd
            nzo.get_extra_blocks.assert_called_with("unsolvable", 1)
            assert datafile in nzo.par2_rewritten

            shutil.copy("tests/data/par2repair/unsolvable/unsolvable.vol21846+1.par2", temp_test_dir)
            finished, readd, _, _ = newsunpack.par2_verify_and_repair(parfile, nzo, "unsolvable", [])
        assert finished
        assert not readd
        with open(datafile, "rb") as f:
            assert f.read() == original


class TestRarExtractFailures:
    """rars errors map onto the fail codes rar_unpack acts on: 1 error, 2 wrong password, 3 corrupt"""

    PAYLOAD = bytes(range(256)) * 400

    @pytest.fixture
    def job(self, tmp_path):
        sabnzbd.PostProcessor = mock.Mock()
        download_path = os.path.join(str(tmp_path), "incomplete")
        os.mkdir(download_path)
        nzo = make_mock_nzo(download_path=download_path, final_name="job", pp_active=True)
        return nzo, os.path.join(str(tmp_path), "complete")

    def write_set(self, nzo, volume_size=None) -> list[str]:
        builder = rars.RarBuilder(version="rar50", level=0, volume_size=volume_size)
        builder.add_bytes(self.PAYLOAD, "show.mkv")
        if volume_size:
            return [os.fspath(path) for path in builder.write(os.path.join(nzo.download_path, "show.part01.rar"))]
        path = os.path.join(nzo.download_path, "show.rar")
        builder.write(path)
        return [path]

    def test_extracts(self, job):
        nzo, complete = job
        volumes = self.write_set(nzo, volume_size=16384)
        assert newsunpack.rar_extract(volumes[0], False, nzo, "show", complete) == (
            0,
            [os.path.join(complete, "show.mkv")],
            volumes,
        )
        with open(os.path.join(complete, "show.mkv"), "rb") as extracted:
            assert extracted.read() == self.PAYLOAD
        # A second time the existing file is kept
        new_files = newsunpack.rar_extract(volumes[0], False, nzo, "show", complete)[1]
        assert new_files == [os.path.join(complete, "show(1).mkv")]

    def test_progress_counts_volumes(self, job):
        nzo, complete = job
        volumes = self.write_set(nzo, volume_size=16384)
        assert newsunpack.rar_extract(volumes[0], False, nzo, "show", complete)[0] == 0
        numrars = len(volumes)
        assert nzo.set_action_line.call_args_list[0] == mock.call("Unpacking", "00/%02d" % numrars)
        assert nzo.set_action_line.call_args_list[-1].args[1].startswith("%02d/%02d " % (numrars, numrars))

    def test_missing_volume_is_an_error(self, job):
        nzo, complete = job
        volumes = self.write_set(nzo, volume_size=16384)
        os.remove(volumes[2])
        assert newsunpack.rar_extract(volumes[0], False, nzo, "show", complete) == (1, [], [])
        assert nzo.fail_msg == "Unpacking failed, unable to find show.part03.rar"

    def test_volumes_out_of_order_is_an_error(self, job):
        nzo, complete = job
        volumes = self.write_set(nzo, volume_size=16384)
        os.rename(volumes[2], volumes[2] + ".tmp")
        os.rename(volumes[3], volumes[2])
        os.rename(volumes[2] + ".tmp", volumes[3])
        assert newsunpack.rar_extract(volumes[0], False, nzo, "show", complete) == (1, [], [])
        assert nzo.fail_msg == "Unpacking failed, RAR volumes are out of order"

    def test_corrupt_data_is_a_crc_error(self, job):
        nzo, complete = job
        (path,) = self.write_set(nzo)
        with open(path, "r+b") as archive:
            archive.seek(os.path.getsize(path) // 2)
            archive.write(b"corrupt")
        assert newsunpack.rar_extract(path, False, nzo, "show", complete) == (3, [], [])
        assert nzo.fail_msg == "Corrupt RAR file"
        assert not os.path.exists(os.path.join(complete, "show.mkv"))

    @pytest.mark.parametrize("version, fail", [("rar50", 3), ("rar29", 2)])
    def test_corrupt_encrypted_data_is_a_password_error_only_before_rar5(self, job, version, fail):
        nzo, complete = job
        builder = rars.RarBuilder(version=version, level=0, password="secret")
        builder.add_bytes(self.PAYLOAD, "show.mkv")
        path = os.path.join(nzo.download_path, "show.rar")
        builder.write(path)
        with open(path, "r+b") as archive:
            archive.seek(os.path.getsize(path) // 2)
            archive.write(b"corrupt")
        assert newsunpack.rar_extract_core(path, False, nzo, "show", complete, "secret") == (fail, [], [])

    def test_corrupt_rar5_data_is_a_password_error_when_the_password_cannot_be_checked(self, job):
        nzo, complete = job
        builder = rars.RarBuilder(level=0, password="secret")
        builder.add_bytes(self.PAYLOAD, "show.mkv")
        path = os.path.join(nzo.download_path, "show.rar")
        builder.write(path)
        with open(path, "r+b") as archive:
            archive.seek(os.path.getsize(path) // 2)
            archive.write(b"corrupt")
        undetermined = mock.Mock(undetermined=["secret"])
        with mock.patch.object(newsunpack.rars, "check_password", return_value=undetermined):
            assert newsunpack.rar_extract_core(path, False, nzo, "show", complete, "secret") == (2, [], [])

    def test_cancel_aborts(self, job):
        nzo, complete = job
        (path,) = self.write_set(nzo)
        nzo.rar_cancellation = rars.CancellationToken()
        nzo.rar_cancellation.cancel()
        assert newsunpack.rar_extract(path, False, nzo, "show", complete) == (1, [], [])
        assert nzo.fail_msg == "Post-processing was aborted"

    @pytest.mark.skipif(sys.platform.startswith("win"), reason="Unix modes")
    def test_read_only_modes_are_not_restored(self, job):
        nzo, complete = job
        builder = rars.RarBuilder(version="rar50", level=0)
        builder.add_directory("locked", mode=0o40500)
        builder.add_bytes(b"data", "locked/show.mkv", mode=0o100400)
        path = os.path.join(nzo.download_path, "show.rar")
        builder.write(path)
        assert newsunpack.rar_extract(path, False, nzo, "show", complete)[0] == 0
        assert os.stat(os.path.join(complete, "locked")).st_mode & stat.S_IWUSR
        assert os.stat(os.path.join(complete, "locked", "show.mkv")).st_mode & stat.S_IWUSR


class UnpackJob:
    """A job with copies of these archives in its download folder"""

    def __init__(self, directory, archives, **nzo_settings):
        self.download_path = long_path(os.path.join(directory, "incomplete"))
        self.complete_path = long_path(os.path.join(directory, "complete"))
        assert create_all_dirs(self.download_path)
        assert create_all_dirs(self.complete_path)
        self.archives = [shutil.copy(path, self.download_path) for path in archives]
        sabnzbd.PostProcessor = mock.Mock()
        settings = {
            "download_path": self.download_path,
            "delete": True,
            "pp_active": True,
            "encrypted": 0,
            **nzo_settings,
        }
        self.nzo = make_mock_nzo(**settings)

    def unpack(self, unpack_function, one_folder=False):
        """Returns the error and the size of each unpacked file, checks that the new files are exactly those"""
        error, new_files = unpack_function(self.nzo, self.complete_path, one_folder, self.archives)
        unpacked = listdir_full(self.complete_path)
        assert {path for path in new_files if not os.path.isdir(path)} == set(unpacked)
        return error, {os.path.relpath(path, self.complete_path): os.path.getsize(path) for path in unpacked}


class TestRarUnpack:
    UNPACKED = {"Testfile_1234.bin": 102400, "testfile.bin": 102400, "My_Test_Download.bin": 102400}
    LONG_FOLDERS = os.path.join(*["very_long_directory_name_" + "x" * 100] * 4)

    def test_rar_unpack(self, tmp_path):
        password = "75f8c9f91969b42eaaadc389739df9ed65e8970f9ad333a146e4f73e3875b69a"
        long_password = (
            "sgq6gxzcjupw6kmn3zk49dudy9iuwkuo4232zm3ygafo3me7wuj47grf3oap3sk6"
            "gfr7d7u6zobvjoxwo98xuuuqa78vqqmhxyxq7ego7modk49bhuw6cahfdqr7hyf"
        )
        # Characters that Windows does not allow are replaced there
        special_name = 'blabla :: bla " bla << || bla ??? CON.bin'
        if sabnzbd.WINDOWS:
            special_name = "blabla __ bla _ bla __ __ bla ___ CON.bin"

        for index, (folder, passwords, unpacked) in enumerate(
            (
                ("basic_rar3", [], self.UNPACKED),
                # RAR3 does not support header encryption
                ("basic_rar3_64", [password], self.UNPACKED),
                ("basic_rar4_16_header", ["75f8c9f91969b42e"], self.UNPACKED),
                # Long password triggers Rar3Sha1 slow path
                ("basic_rar4_64_header", [password], self.UNPACKED),
                # Password truncated to 127
                ("basic_rar4_128_header", [long_password], self.UNPACKED),
                ("basic_rar5_64_header_blake2", ["wrong", password], self.UNPACKED),
                (
                    "test_passworded{{secret}}",
                    ["wrong", "secret"],
                    {"testfile.bin": 102400, "My_Test_Download.bin": 102400},
                ),
                # Stop after the right password
                (
                    "test_passworded{{secret}}",
                    ["secret", "wrong"],
                    {"testfile.bin": 102400, "My_Test_Download.bin": 102400},
                ),
                ("unicode_rar", [], {"我喜欢编程_My_Test_Download.bin": 102400}),
                ("rar_invalid_windows", [], {special_name: 104857600}),
                (
                    "rar_long_path_inside",
                    [],
                    {os.path.join(self.LONG_FOLDERS, name): size for name, size in self.UNPACKED.items()},
                ),
            )
        ):
            archives = sorted(glob.glob(os.path.join("tests", "data", glob.escape(folder), "*.rar")))
            job = UnpackJob(tmp_path / str(index), archives, meta={"password": passwords})
            assert job.unpack(newsunpack.rar_unpack) == (0, unpacked), folder
            assert os.listdir(job.download_path) == [], folder

    def test_rar_unpack_long_path(self, tmp_path):
        """Both the download and the complete folder are longer than 260 characters"""
        job = UnpackJob(tmp_path / self.LONG_FOLDERS, ["tests/data/basic_rar5/testfile.rar"])
        assert job.unpack(newsunpack.rar_unpack) == (0, self.UNPACKED)
        assert os.listdir(job.download_path) == []

    def test_rar_unpack_one_folder(self, tmp_path):
        job = UnpackJob(tmp_path, ["tests/data/rar_long_path_inside/long_path_in_rar.rar"])
        assert job.unpack(newsunpack.rar_unpack, one_folder=True) == (0, self.UNPACKED)

    def test_rar_unpack_no_delete(self, tmp_path):
        job = UnpackJob(tmp_path, ["tests/data/basic_rar5/testfile.rar"], delete=False)
        assert job.unpack(newsunpack.rar_unpack) == (0, self.UNPACKED)
        assert os.listdir(job.download_path) == ["testfile.rar"]

    def test_rar_unpack_reports_every_failed_set(self, tmp_path):
        good, locked = "tests/data/basic_rar5/testfile.rar", "tests/data/test_passworded{{secret}}/passworded-file.rar"
        for case, archives in (("first", [locked, good]), ("last", [good, locked])):
            job = UnpackJob(tmp_path / case, archives)
            assert job.unpack(newsunpack.rar_unpack) == (2, self.UNPACKED), case
            assert os.listdir(job.download_path) == ["passworded-file.rar"], case

    def test_rar_unpack_wrong_password(self, tmp_path):
        archive = "tests/data/test_passworded{{secret}}/passworded-file.rar"
        job = UnpackJob(tmp_path, [archive], password="wrongpassword")
        assert job.unpack(newsunpack.rar_unpack) == (2, {})
        assert os.listdir(job.download_path) == ["passworded-file.rar"]


@pytest.mark.skipif(sys.version_info < (3, 12), reason="tarfile extraction filter requires Python 3.12 or later")
class TestTarUnpack:
    @staticmethod
    def _make_tar(path, members: dict[str, bytes], **attributes):
        """Write a tar file, the attributes are set on each member"""
        with tarfile.open(path, "w") as tar:
            for name, data in members.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                for attribute, value in attributes.items():
                    setattr(info, attribute, value)
                tar.addfile(info, io.BytesIO(data))
        return str(path)

    def test_basic_tar_unpack(self, tmp_path):
        job = UnpackJob(tmp_path, ["tests/data/test_tar/testfile.tar"])
        assert job.unpack(newsunpack.tar_unpack) == (False, {"My_Test_Download.bin": 102400})
        assert os.listdir(job.download_path) == []

    def test_path_traversal_tar_unpack(self, tmp_path):
        job = UnpackJob(tmp_path, [self._make_tar(tmp_path / "bad.tar", {"../evil.txt": b"evil"})])
        assert newsunpack.tar_unpack(job.nzo, job.complete_path, False, job.archives) == (True, [])
        assert not (tmp_path / "evil.txt").exists()

    def test_a_failed_tar_is_kept(self, tmp_path):
        """Also when part of it was unpacked"""
        tar_path = self._make_tar(tmp_path / "cut.tar", {"one.txt": b"one", "two.txt": bytes(20000)})
        os.truncate(tar_path, 5000)
        job = UnpackJob(tmp_path, [tar_path])
        assert job.unpack(newsunpack.tar_unpack)[0] is True
        assert os.listdir(job.download_path) == ["cut.tar"]

    def test_link_members_skipped_tar_unpack(self, tmp_path):
        """A download never needs links, and even one that stays inside the folder is enough
        to redirect a later rename out of it, so they are dropped instead of extracted"""
        tar_path = self._make_tar(tmp_path / "links.tar", {"file.txt": b"test"})
        with tarfile.open(tar_path, "a") as tar:
            # tarfile.data_filter() allows this one: the target stays inside the folder
            for name, link_type, target in (
                ("pivot", tarfile.SYMTYPE, "."),
                ("hardlink.txt", tarfile.LNKTYPE, "file.txt"),
            ):
                link = tarfile.TarInfo(name)
                link.type = link_type
                link.linkname = target
                tar.addfile(link)

        job = UnpackJob(tmp_path, [tar_path])
        assert job.unpack(newsunpack.tar_unpack) == (False, {"file.txt": 4})
        assert os.listdir(job.complete_path) == ["file.txt"]

    @needs_symlinks
    def test_pre_existing_link_in_destination(self, tmp_path):
        """A link left in the folder by another unpacker cannot be used to write a member
        through it, because tarfile.data_filter() resolves the destination"""
        job = UnpackJob(tmp_path, [self._make_tar(tmp_path / "prelink.tar", {"sub/evil.txt": b"evil"})])
        outside = tmp_path / "outside"
        outside.mkdir()
        os.symlink(outside, os.path.join(job.complete_path, "sub"))

        assert newsunpack.tar_unpack(job.nzo, job.complete_path, False, job.archives) == (True, [])
        assert not os.listdir(outside)

    @needs_symlinks
    def test_dangling_link_not_used_as_unique_name(self, tmp_path):
        """get_unique_filename() picks the name after data_filter() approved the original, so
        a dangling link is neither a free name nor a way out of the folder"""
        job = UnpackJob(tmp_path, [self._make_tar(tmp_path / "unique.tar", {"victim.txt": b"evil"})])
        # Occupy the plain name, so a unique one has to be picked
        victim = create_file(os.path.join(job.complete_path, "victim.txt"), b"keep")
        # The name that gets picked next is a link that points out of the folder
        os.symlink(os.path.join("..", "outside.txt"), os.path.join(job.complete_path, "victim.1.txt"))

        newsunpack.tar_unpack(job.nzo, job.complete_path, False, job.archives)

        assert not (tmp_path / "outside.txt").exists()
        with open(victim, "rb") as file:
            assert file.read() == b"keep"

    @pytest.mark.skipif(sys.platform.startswith("win"), reason="Unix modes")
    def test_owner_permissions_sanitized_tar_unpack(self, tmp_path):
        """A file owned by root that everyone can read, write and execute"""
        root = {"uid": 0, "gid": 0, "uname": "root", "gname": "root", "mode": 0o777}
        job = UnpackJob(tmp_path, [self._make_tar(tmp_path / "owner.tar", {"file.txt": b"test"}, **root)])
        assert job.unpack(newsunpack.tar_unpack) == (False, {"file.txt": 4})
        result = os.stat(os.path.join(job.complete_path, "file.txt"))
        assert result.st_mode & 0o777 == 0o666 & ~sabnzbd.ORG_UMASK
        assert (result.st_uid, result.st_gid) == (os.getuid(), os.getgid())

    def test_one_folder_tar_unpack(self, tmp_path):
        """Files with the same name do not overwrite each other"""
        job = UnpackJob(tmp_path, [self._make_tar(tmp_path / "flat.tar", {"0/file.txt": b"a", "1/file.txt": b"bb"})])
        assert job.unpack(newsunpack.tar_unpack, one_folder=True) == (False, {"file.txt": 1, "file.1.txt": 2})


@pytest.mark.config(
    {
        "enable_filejoin": False,
        "enable_tsjoin": False,
        "enable_tar": False,
        "enable_7zip": False,
        "enable_recursive": False,
    }
)
class TestUnpackNestedRarSets:
    """A rar set can live in a subfolder of the download path: quick-check moves the volumes
    into a folder of their own when the par2 set stores them that way.

    Everything hangs off build_filelists() being told about that folder. It is what makes
    unpacker() call rar_unpack(). Miss the volumes and post-processing unpacks nothing
    and moves the raw rars to the complete folder.
    """

    SUBDIR = "Foo.Bar.S05E03.1080p"

    @staticmethod
    def _create_job(tmp_path, subdir: str = "") -> tuple[mock.Mock, str]:
        """Job with one rar set in <download_path>/<subdir>, returns the nzo and complete path"""
        download_path = os.path.join(str(tmp_path), "incomplete")
        complete_path = os.path.join(str(tmp_path), "complete")
        assert create_all_dirs(os.path.join(download_path, subdir))
        assert create_all_dirs(complete_path)
        shutil.copy(os.path.join("tests", "data", "basic_rar3", "testfile.rar"), os.path.join(download_path, subdir))

        newsunpack.find_programs(".")
        sabnzbd.PostProcessor = mock.Mock()

        nzo = make_mock_nzo(
            download_path=download_path,
            final_name="Foo.Bar.S05.1080p",
            delete=True,
            pp_active=True,
            # As NzbObject.sub_directories() would report it for a job assembled into it
            sub_directories=mock.Mock(return_value={os.path.join(download_path, subdir)} if subdir else set()),
        )
        return nzo, complete_path

    def test_build_filelists_only_scans_known_subfolders(self, tmp_path):
        """The download path stays non-recursive, only folders we were told about are added"""
        rar_dir = os.path.join(str(tmp_path), self.SUBDIR)
        assert create_all_dirs(rar_dir)
        rar_path = os.path.join(rar_dir, "testfile.rar")
        shutil.copy(os.path.join("tests", "data", "basic_rar3", "testfile.rar"), rar_path)

        _joinables, rars, _sevens, _ts, _tars = build_filelists(str(tmp_path))
        assert rars == []

        _joinables, rars, _sevens, _ts, _tars = build_filelists(str(tmp_path), extra_dirs=[rar_dir])
        assert rars == [rar_path]

    def test_sub_directories_reports_only_local_subfolders(self, tmp_path):
        """Where the job assembled its files (nzf.filename) plus anything par2cmdline
        restored into a folder during repair (nzo.renames)"""
        download_path = str(tmp_path)
        nzo = make_mock_nzo(
            download_path=download_path,
            finished_files=[
                mock.Mock(filename=os.path.join(self.SUBDIR, "testfile.rar")),
                mock.Mock(filename="testfile.r00"),
            ],
            renames={
                os.path.join("Sample", "sample.mkv"): "obfuscated",
                os.path.join(os.pardir, "escaped.rar"): "obfuscated.2",
            },
        )

        assert sabnzbd.nzb.NzbObject.sub_directories(nzo) == {
            os.path.join(download_path, self.SUBDIR),
            os.path.join(download_path, "Sample"),
        }

    def test_unpacker_unpacks_rars_in_subfolder(self, tmp_path):
        """Without a DirectUnpacker in play the set still has to be unpacked, not moved as-is"""
        nzo, complete_path = self._create_job(tmp_path, self.SUBDIR)

        error, newfiles = newsunpack.unpacker(nzo, complete_path, False)

        assert not error
        assert newfiles, "the rar set in the subfolder was never found, so nothing was unpacked"
        assert os.path.exists(os.path.join(complete_path, "testfile.bin"))

    def test_rar_unpack_deletes_every_volume_it_read(self, tmp_path):
        """Volumes rars reads beyond those the scan listed are deleted too"""
        nzo, complete_path = self._create_job(tmp_path)
        nzo.direct_unpacker = None
        os.remove(os.path.join(nzo.download_path, "testfile.rar"))
        builder = rars.RarBuilder(version="rar29", level=0, volume_size=16384)
        builder.add_bytes(os.urandom(60000), "show.mkv")
        volumes = [os.fspath(path) for path in builder.write(os.path.join(nzo.download_path, "show.rar"))]
        assert len(volumes) > 2

        fail, newfiles = newsunpack.rar_unpack(nzo, complete_path, False, volumes[:1])

        assert not fail
        assert newfiles == [os.path.join(complete_path, "show.mkv")]
        assert os.listdir(nzo.download_path) == []

    def test_rar_unpack_keeps_sets_differing_only_in_normalization_apart(self, tmp_path):
        """Two archives whose names differ only in NFC and NFD form are separate sets"""
        nzo, complete_path = self._create_job(tmp_path)
        nfc_path = os.path.join(nzo.download_path, unicodedata.normalize("NFC", "frènch_german_demö.rar"))
        nfd_path = os.path.join(nzo.download_path, unicodedata.normalize("NFD", "frènch_german_demö.rar"))

        with mock.patch.object(newsunpack, "rar_extract", return_value=(0, [], [])) as rar_extract:
            fail, _newfiles = newsunpack.rar_unpack(nzo, complete_path, False, [nfc_path, nfd_path])

        assert not fail
        assert [args.args[0] for args in rar_extract.call_args_list] == [nfc_path, nfd_path]


class FinishedFile:
    """A file on disk, with the crc32 of what was downloaded"""

    def __init__(self, directory, filename, crc32):
        self.directory = directory
        self.filename = filename
        self.crc32 = crc32
        create_file(self.filepath, filename.encode())

    @property
    def filepath(self):
        return os.path.join(self.directory, self.filename)


class TestQuickCheck:
    # Files that were downloaded and files that are expected by crc32, the result, and the renames
    CASES = {
        "correct": ({"a.rar": 1, "b.rar": 2}, {"a.rar": 1, "b.rar": 2}, True, {}),
        "wrong crc32": ({"a.rar": 1, "b.rar": 3}, {"a.rar": 1, "b.rar": 2}, False, {}),
        "unknown crc32": ({"a.rar": None}, {"a.rar": 1}, False, {}),
        "missing": ({"a.rar": 1}, {"a.rar": 1, "b.rar": 2}, False, {}),
        "ignored extension": ({"a.rar": 1, "a.nfo": 3}, {"a.rar": 1, "a.nfo": 2, "b.nfo": 4}, True, {}),
        "renamed": ({"x1": 1, "x2": 2}, {"b.rar": 2, "sub/a.rar": 1}, True, {"x1": "sub/a.rar", "x2": "b.rar"}),
        "renamed and wrong": ({"x1": 1, "x2": 3}, {"a.rar": 1, "b.rar": 2}, False, {"x1": "a.rar"}),
    }

    @staticmethod
    def _check(directory, files, check, renames, case):
        """Run the check on a job with these files and verify what was renamed, returns the result"""
        finished_files = [FinishedFile(str(directory), name, crc32) for name, crc32 in files.items()]
        nzo = make_mock_nzo(download_path=str(directory), finished_files=finished_files)

        result = check(nzo)

        for name, nzf in zip(files, finished_files):
            assert nzf.filename == os.path.normpath(renames.get(name, name)), case
            with open(nzf.filepath, "rb") as file:
                assert file.read() == name.encode(), case
        if renames:
            nzo.renamed_file.assert_called_once_with({os.path.normpath(new): old for old, new in renames.items()})
        else:
            nzo.renamed_file.assert_not_called()
        return result

    @staticmethod
    def _quick_check(par2pack, size):
        def check(nzo):
            nzo.par2packs = {"set": {name: FilePar2Info(name, b"", size, crc32) for name, crc32 in par2pack.items()}}
            return newsunpack.quick_check_set("set", nzo)

        return check

    def test_quick_check_set(self, tmp_path):
        for case, (files, par2pack, expected, renames) in self.CASES.items():
            size = len(next(iter(files)))
            check = self._quick_check(par2pack, size)
            assert self._check(tmp_path / case, files, check, renames, case) is expected, case

        # Same crc32, but not the size that par2 has for it
        assert self._check(tmp_path / "size", {"a.rar": 1}, self._quick_check({"a.rar": 1}, 6), {}, "size") is False
        # A file that was already matched is not renamed to another one with the same content
        check = self._quick_check({"a.rar": 1, "b.rar": 1}, 5)
        assert self._check(tmp_path / "twins", {"a.rar": 1}, check, {}, "twins") is False

    def test_sfv_check(self, tmp_path):
        for case, (files, listed, expected, renames) in self.CASES.items():
            sfv_path = tmp_path / (case + ".sfv")
            sfv_path.write_text("; comment\n" + "".join("%s %08X\n" % line for line in listed.items()))

            def check(nzo):
                return newsunpack.sfv_check([str(sfv_path)], nzo)

            assert self._check(tmp_path / case, files, check, renames, case) is expected, case

        # A file that is listed is not renamed to another one with the same content, in any order
        for index, lines in enumerate(("a.rar 00000001\nb.rar 00000001\n", "b.rar 00000001\na.rar 00000001\n")):
            sfv_path.write_text(lines)
            assert self._check(tmp_path / f"twins{index}", {"a.rar": 1}, check, {}, lines) is False

    def test_sfv_check_blocks_path_traversal(self, tmp_path):
        sfv_path = tmp_path / "check.sfv"
        sfv_path.write_text("../escaped.bin 00000001\n")

        def check(nzo):
            return newsunpack.sfv_check([str(sfv_path)], nzo)

        assert self._check(tmp_path / "job", {"x1": 1}, check, {}, "traversal") is False
        assert not (tmp_path / "escaped.bin").exists()


@pytest.mark.usefixtures("clean_cache_dir")
class TestExternalProcessingEnv:
    """Harness for the SAB_* environment variables passed to post-processing scripts.

    external_processing() builds the environment (via create_env) and runs a user script.
    These tests invoke a *real* receiving script that captures every SAB_* variable it sees
    and echoes them back as JSON, so any SAB_* variable can be asserted on. The round-trip
    proves the script decodes exactly the values SAB sent.
    """

    # Receiving script: capture every SAB_* variable and echo it back. SAB_FILES is the only
    # variable SAB JSON-encodes, so it is the only one this script json-decodes; all other
    # values are passed through as plain strings. The script deliberately has no shebang,
    # so build_and_run_command() prepends the current interpreter (sys.executable) and it
    # runs under the same Python as the test suite. The captured mapping is re-emitted as
    # ASCII-safe JSON purely to ferry it back over stdout, independent of the console encoding.
    RECEIVING_SCRIPT = (
        "import os, json\n"
        "env = {k: v for k, v in os.environ.items() if k.startswith('SAB_')}\n"
        "if 'SAB_FILES' in env:\n"
        "    env['SAB_FILES'] = json.loads(env['SAB_FILES'])\n"
        "print(json.dumps(env))\n"
    )

    # Realistic defaults so every SAB_<field> derived from the NZO is a clean string unless
    # a test overrides it. Keys mirror newsunpack.ENV_NZO_FIELDS.
    NZO_DEFAULTS = {
        "bytes": 1024,
        "bytes_downloaded": 1024,
        "bytes_tried": 1024,
        "cat": "movies",
        "correct_password": "",
        "duplicate": False,
        "duplicate_key": "",
        "encrypted": 0,
        "fail_msg": "",
        "filename": "test.nzb",
        "final_name": "Test Job",
        "group": "alt.binaries.test",
        "nzo_id": "SABnzbd_nzo_abc123",
        "oversized": False,
        "password": "",
        "pp": 3,
        "priority": 0,
        "repair": True,
        "script": "recv.py",
        "status": "Completed",
        "unpack": True,
        "unwanted_ext": 0,
        "url": "",
    }

    @staticmethod
    def _write_receiving_script(directory: str) -> str:
        """Write the receiving script and give it the execute bit post-proc scripts need."""
        script_path = os.path.join(directory, "recv_sab_env.py")
        with open(script_path, "w", encoding="utf-8") as script_file:
            script_file.write(TestExternalProcessingEnv.RECEIVING_SCRIPT)
        os.chmod(
            script_path,
            os.stat(script_path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH,
        )
        return script_path

    @classmethod
    def _make_nzo(cls, admin_dir: str, overrides: dict):
        """A mock NZO with clean string values for every field create_env reads."""
        return make_mock_nzo(
            **{**cls.NZO_DEFAULTS, **overrides},
            admin_path=admin_dir,
            avg_bps_total=0,
            avg_bps_freq=0,
            avg_date=datetime.datetime(2026, 1, 1),
        )

    def _run(self, filenames=None, status=0, nzo_overrides=None):
        """Invoke external_processing with a real script.

        Returns (sab_env, complete_dir, ret) where 'sab_env' is the dict of every SAB_*
        variable exactly as the receiving script saw it.
        """
        base = long_path(os.path.join(SAB_CACHE_DIR, "sab_env"))
        complete_dir = os.path.join(base, "complete")
        admin_dir = os.path.join(base, JOB_ADMIN)
        assert create_all_dirs(complete_dir), f"Failed to create {complete_dir}"
        assert create_all_dirs(admin_dir), f"Failed to create {admin_dir}"

        script_path = self._write_receiving_script(base)

        # Full paths as external_processing receives them
        newfiles = [os.path.join(complete_dir, name) for name in (filenames or [])]

        nzo = self._make_nzo(admin_dir, nzo_overrides or {})
        sabnzbd.PostProcessor = mock.Mock()
        output, ret = newsunpack.external_processing(script_path, nzo, complete_dir, status, newfiles)

        sab_env = json.loads(output)
        return sab_env, clip_path(complete_dir), ret

    def test_sab_files(self):
        """The files below the complete folder, sorted and relative to it"""
        for filenames, expected in (
            ([], []),
            (
                [
                    "root.mkv",
                    'quote".mkv',
                    "back\\slash.mkv",
                    "tab\tchar.txt",
                    "new\nline.txt",
                    "control\x01.dat",
                    "flag_🏴\u200d☠️.txt",
                    "naïve 测试 ملف Ω.mkv",
                    os.path.join("Season 1", "épisode 🎬.mkv"),
                ],
                [
                    os.path.join("Season 1", "épisode 🎬.mkv"),
                    "back\\slash.mkv",
                    "control\x01.dat",
                    "flag_🏴\u200d☠️.txt",
                    "naïve 测试 ملف Ω.mkv",
                    "new\nline.txt",
                    'quote".mkv',
                    "root.mkv",
                    "tab\tchar.txt",
                ],
            ),
        ):
            sab_env, _complete_dir, ret = self._run(filenames=filenames)
            assert ret == 0
            assert sab_env["SAB_FILES"] == expected

    def test_sab_nzo_fields(self):
        """Arrive at the script unchanged, except that booleans are 1 or 0 and None is empty"""
        sab_env, _complete_dir, ret = self._run(
            nzo_overrides={
                "cat": "tv 📺",
                "final_name": "Naïve.Show.测试.S01",
                "group": 'alt."quoted".group',
                "pp": 2,
                "repair": True,
                "duplicate": False,
                "password": None,
            }
        )
        assert ret == 0
        for env_var, value in (
            ("SAB_CAT", "tv 📺"),
            ("SAB_FINAL_NAME", "Naïve.Show.测试.S01"),
            ("SAB_GROUP", 'alt."quoted".group'),
            ("SAB_PP", "2"),
            ("SAB_REPAIR", "1"),
            ("SAB_DUPLICATE", "0"),
            ("SAB_PASSWORD", ""),
            ("SAB_NZO_ID", "SABnzbd_nzo_abc123"),
        ):
            assert sab_env[env_var] == value, env_var

    def test_sab_always_supplied_fields(self):
        """The always-present SAB_* variables reflect the arguments and SAB globals."""
        sab_env, complete_dir, ret = self._run(status=2)
        assert ret == 0
        assert sab_env["SAB_VERSION"] == sabnzbd.__version__
        assert sab_env["SAB_COMPLETE_DIR"] == complete_dir
        assert sab_env["SAB_PP_STATUS"] == "2"
