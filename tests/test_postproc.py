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
tests.test_postproc- Tests of various functions in newspack, among which rar_renamer()
"""

import functools
import os
import random
import shutil
from unittest import mock

import pytest
import rars

import sabnzbd
import sabnzbd.config
from sabnzbd import postproc
from sabnzbd.constants import ONDISK_FILE, ONDISK_VERSION, VERIFIED_FILE, Status
from sabnzbd.config import ConfigCat, ConfigSorter
from sabnzbd.deobfuscate_filenames import deobfuscate
from sabnzbd.directunpacker import DirectUnpacker
from sabnzbd.filesystem import clip_path, globber_full, load_data, save_data
from sabnzbd.nzb import NzbObject
from tests.testhelper import SAB_CACHE_DIR, SAB_DATA_DIR, create_file, make_mock_nzo


def write_rar_set(directory) -> list[str]:
    builder = rars.RarBuilder(level=0, volume_size=40000)
    builder.add_bytes(random.Random(5).randbytes(150000), "show.mkv")
    return [os.fspath(path) for path in builder.write(os.path.join(directory, "show.part01.rar"))]


def damage(volume: str):
    with open(volume, "r+b") as file:
        file.seek(20000)
        file.write(b"corrupt")


class TestRarCheck:
    @pytest.fixture
    def nzo(self, tmp_path):
        return make_mock_nzo(final_name="show", download_path=str(tmp_path), pp_active=True)

    def test_verifies_an_intact_set(self, tmp_path, nzo):
        assert postproc.try_rar_check(nzo, write_rar_set(tmp_path))

    def test_fails_a_damaged_set(self, tmp_path, nzo):
        volumes = write_rar_set(tmp_path)
        damage(volumes[2])
        assert not postproc.try_rar_check(nzo, volumes)
        assert nzo.fail_msg == "RAR files failed to verify"

    def test_a_passworded_set_is_left_to_unpack(self, nzo):
        for data_dir in ("basic_rar5_64", "basic_rar5_64_header_blake2"):
            assert postproc.try_rar_check(nzo, [os.path.join(SAB_DATA_DIR, data_dir, "testfile.rar")]), data_dir
            assert "Passworded" in nzo.set_unpack_info.call_args.args[1], data_dir

    def test_cancelled_verification_fails(self, tmp_path, nzo):
        nzo.rar_cancellation = rars.CancellationToken()
        nzo.rar_cancellation.cancel()

        assert not postproc.try_rar_check(nzo, write_rar_set(tmp_path))
        assert nzo.fail_msg == ""


@pytest.fixture
def complete_dir(tmp_path, monkeypatch) -> str:
    """A configuration that was read, so sorters and categories can be added, with its own complete folder"""
    sabnzbd.config.read_config(os.fspath(tmp_path / "sabnzbd.ini"))
    path = os.fspath(tmp_path / "complete")
    monkeypatch.setattr(sabnzbd.cfg.complete_dir, "get_path", lambda: path)
    return path


class TestRarRenamer:
    def test_rar_renamer(self, tmp_path):
        for data_dir, renamed, file_counts in (
            # The obfuscated names match *-*-*-*-*
            ("obfuscated_single_rar_set", 7, {"*part007.rar": 1, "*-*-*-*-*": 0}),
            ("obfuscated_two_rar_sets", 16, {"*part007.rar": 2, "*part009.rar": 1, "*-*-*-*-*": 0}),
            ("obfuscated_but_no_rar", 0, {"*.rar": 0, "*-*-*-*-*": 6}),
            ("obfuscated_single_rar_set_missing_first_rar", 6, {"*.rar": 6, "*-*-*-*-*": 0}),
            # Which volume belongs to which set is unknown when some are missing
            ("obfuscated_double_rar_set_missing_rar", 0, {"*.rar": 0, "*-*-*-*-*": 8}),
            ("fully_encrypted_and_obfuscated_rars", 0, {"*.rar": 0, "*-*-*-*-*": 6}),
        ):
            workdir = shutil.copytree(os.path.join(SAB_DATA_DIR, data_dir), os.path.join(tmp_path, data_dir))
            nzo = make_mock_nzo(final_name="somedownloadname", download_path=workdir)
            assert postproc.rar_renamer(nzo) == renamed, data_dir
            assert {pattern: len(globber_full(workdir, pattern)) for pattern in file_counts} == file_counts, data_dir

    def test_rar_sets_missing_first_volume(self):
        for names, expected in (
            ([], False),
            (["a.rar", "a.r00", "a.r01"], False),
            (["a.part01.rar", "a.part02.rar"], False),
            (["a.part1.rar", "a.part2.rar"], False),
            (["a.rar", "a.r00", "b.part01.rar", "b.part02.rar"], False),
            (["a.part02.rar", "a.part03.rar"], True),
            (["a.r00", "a.r01"], True),
            # Every volume has its own name
            (["aaa.rar", "bbb.r00", "ccc.r01"], True),
        ):
            volumes = [os.path.join("dir", name) for name in names]
            assert postproc.rar_sets_missing_first_volume(volumes) is expected, names


class TestExtractionPath:
    JOB = "FOSS.Rules.S23E06.2160p-SABnzbd"

    @pytest.fixture
    def category_in_program_dir(self, monkeypatch, tmp_path, complete_dir):
        """Bypasses the validator, like a link that changed after the category folder was set"""
        prog_dir = os.path.join(tmp_path, "prog")
        os.makedirs(os.path.join(prog_dir, "interfaces"))
        monkeypatch.setattr(sabnzbd, "DIR_PROG", prog_dir)
        category = mock.Mock()
        category.dir.return_value = os.path.join(prog_dir, "interfaces*")
        monkeypatch.setattr(postproc.config, "get_category", lambda cat="*": category)
        return prog_dir

    def test_not_in_program_dir(self, category_in_program_dir):
        """A category folder that points into the program folder fails the job"""
        with pytest.raises(IOError):
            postproc.prepare_extraction_path(make_mock_nzo(cat="movies"))
        assert os.listdir(os.path.join(category_in_program_dir, "interfaces")) == []

    def test_parent_of_program_dir(self, category_in_program_dir, tmp_path):
        """Only without a job folder can files be written into the program folder from a folder above it"""
        category = postproc.config.get_category()
        category.dir.return_value = os.fspath(tmp_path)
        _, workdir_complete, _, _, _ = postproc.prepare_extraction_path(make_mock_nzo(cat="movies"))
        assert os.path.dirname(clip_path(workdir_complete)) == os.fspath(tmp_path)

        category.dir.return_value = os.path.join(tmp_path, "*")
        with pytest.raises(IOError):
            postproc.prepare_extraction_path(make_mock_nzo(cat="movies"))

    @staticmethod
    def _add_sorter(sort_string: str, category: str = "tv"):
        ConfigSorter(
            "test_sorter",
            {"order": 0, "sort_string": sort_string, "sort_cats": [category], "sort_type": [], "is_active": 1},
        )

    @pytest.mark.parametrize("folder_rename", [True, False])
    @pytest.mark.parametrize("marker", ["", ".marker"])
    def test_prepare_extraction_path(self, complete_dir, folder_rename, marker):
        sabnzbd.cfg.folder_rename.set(folder_rename)
        sabnzbd.cfg.marker_file.set(marker)
        # A category without a folder gets that of the default category
        ConfigCat("*", {"order": 0, "dir": "default"})

        for category_dir, sort_cat, sort_string, parent, has_job_dir in (
            ("", "movies", "%sn (%r)", "default", True),
            ("plain", "movies", "%sn (%r)", "plain", True),
            ("shared*", "movies", "%sn (%r)", "shared", False),
            ("no_sort_string", "tv", "", "no_sort_string", True),
            # Sorting always needs a job folder, whether or not it also renames the files
            ("sorted", "tv", "%sn (%r)", "sorted/Foss Rules (2160p)", True),
            ("sorted_shared*", "tv", "%sn (%r)", "sorted_shared/Foss Rules (2160p)", True),
            ("sorted_files", "tv", "%sn (%r)/file.%ext", "sorted_files/Foss Rules (2160p)", True),
        ):
            ConfigCat("tv", {"order": 1, "dir": category_dir})
            self._add_sorter(sort_string, sort_cat)
            parent = os.path.join(complete_dir, *parent.split("/"))
            # The second job has the same name
            for name in (self.JOB, self.JOB + ".1"):
                case = (category_dir, sort_cat, sort_string, name)
                tmp_workdir, workdir, sorter, no_job_dir, marker_file = postproc.prepare_extraction_path(
                    make_mock_nzo(final_name=self.JOB, cat="tv")
                )
                tmp_name = "_UNPACK_" + name if folder_rename else name
                assert clip_path(workdir) == (os.path.join(parent, name) if has_job_dir else parent), case
                assert clip_path(tmp_workdir) == (os.path.join(parent, tmp_name) if has_job_dir else parent), case
                assert no_job_dir is not has_job_dir, case
                assert sorter.sorter_active is (parent.endswith("(2160p)")), case
                # Other programs leave the folder alone while it has the marker
                assert os.listdir(tmp_workdir) == ([marker] if marker and has_job_dir else []), case
                assert bool(marker_file) is bool(marker and has_job_dir), case

    def test_sorted_folder_is_contained(self, complete_dir):
        """Values taken from the job can never move the sorted folder out of the Complete folder"""
        for sort_string, final_name, nzo_info in (
            ("%t/Season %s", "Show.S01E02.720p", {"propername": "../../../../outside/evil"}),
            ("%t/Season %s", "Show.S01E02.720p", {"propername": ".../.../.../outside/evil"}),
            ("%t/Season %s", "Show.S01E02.720p", {"propername": "..../..../..../..../outside/evil"}),
            ("%t/Season %s", "Show.S01E02.720p", {"propername": "..\\..\\..\\outside\\evil"}),
            ("%t/Season %s", "Show.S01E02.720p", {"propername": "/outside/evil"}),
            ("%t/Season %s", "Show.S01E02.720p", {"propername": "C:\\outside\\evil"}),
            ("%t/%en", "Show.S01E02.720p", {"episodename": ".../.../.../outside/evil"}),
            ("%y/%t", "Show.S01E02.720p", {"year": ".../.../.../outside"}),
            ("%y/%t", "Show.S01E02.720p", {"year": "/outside"}),
            ("%dn", "_..._", {}),
            ("%dn/%dn", "_..._", {}),
            ("%dn/%dn", "_.._", {}),
            ("{.}{.}/{.}{.}/%t", "Show.S01E02.720p", {}),
        ):
            self._add_sorter(sort_string)
            path, sorter, _ = postproc.get_complete_directory(
                make_mock_nzo(final_name=final_name, cat="tv", nzo_info=nzo_info)
            )
            assert sorter.sorter_active, (sort_string, nzo_info)
            assert os.path.commonpath((complete_dir, clip_path(path))) == complete_dir, (sort_string, nzo_info)

    def test_sorted_outside_complete(self, complete_dir, tmp_path):
        """A sorted folder that still ends up outside fails the job"""
        outside = os.path.join(tmp_path, "other")
        self._add_sorter("%t")
        with mock.patch.object(postproc.Sorter, "get_final_path", return_value=outside):
            with pytest.raises(IOError):
                postproc.prepare_extraction_path(make_mock_nzo(final_name=self.JOB, cat="tv"))
        assert not os.path.exists(outside)

    def test_absolute_sort_string(self, complete_dir, tmp_path):
        """An absolute sort string is a choice of the user"""
        self._add_sorter(os.path.join(tmp_path, "sorted", "%sn"))
        _, workdir_complete, _, _, _ = postproc.prepare_extraction_path(make_mock_nzo(final_name=self.JOB, cat="tv"))
        assert clip_path(workdir_complete) == os.path.join(tmp_path, "sorted", "Foss Rules", self.JOB)

    def test_once_per_job(self, complete_dir):
        nzo = make_mock_nzo(final_name="once_per_job")
        assert postproc.prepare_extraction_path(nzo) is postproc.prepare_extraction_path(nzo)


class TestQueueChoice:
    @staticmethod
    def _process(nzo) -> postproc.PostProcessor:
        with (
            mock.patch.object(postproc.PostProcessor, "load"),
            mock.patch.object(postproc.PostProcessor, "save"),
            mock.patch("sabnzbd.postproc.history_updated"),
        ):
            post_processor = postproc.PostProcessor()
            post_processor.process(nzo)
        return post_processor

    def test_direct_unpack_that_never_started_is_not_fast_tracked(self):
        """Every job with a RAR file gets a DirectUnpacker, also when Direct Unpack is disabled"""
        nzo = make_mock_nzo(finished_files=[])
        DirectUnpacker(nzo)
        post_processor = self._process(nzo)
        assert post_processor.fast_queue.empty()
        assert post_processor.slow_queue.get_nowait() is nzo

    def test_direct_unpack_with_work_is_fast_tracked(self):
        nzo = make_mock_nzo(direct_unpacker=mock.Mock(has_work=True))
        post_processor = self._process(nzo)
        assert post_processor.fast_queue.get_nowait() is nzo
        assert post_processor.slow_queue.empty()


class TestCancelPP:
    def test_cancels_a_job_that_is_not_first_in_the_queue(self):
        first, active = (make_mock_nzo(nzo_id=nzo_id, pp_active=nzo_id == "active") for nzo_id in ("first", "active"))
        with mock.patch.object(postproc.PostProcessor, "load"):
            post_processor = postproc.PostProcessor()
        post_processor.history_queue = [first, active]
        post_processor.external_process = mock.Mock()
        active.rar_cancellation = rars.CancellationToken()
        active.par2_sessions = {"set": mock.Mock()}

        assert post_processor.cancel_pp(["active"])

        assert not active.pp_active
        active.abort_direct_unpacker.assert_called_once()
        post_processor.external_process.kill.assert_called_once()
        active.par2_sessions["set"].repairer.cancel.assert_called_once()
        assert active.rar_cancellation.is_cancelled()
        first.abort_direct_unpacker.assert_not_called()
        assert not post_processor.cancel_pp(["unknown"])

        # Still waiting, so there is nothing to cancel yet
        assert first.rar_cancellation is None
        assert post_processor.cancel_pp(["first"])
        post_processor.external_process.kill.assert_called_once()


class TestGetLastLine:
    def test_get_last_line(self):
        for txt, expected in (
            ("", ""),
            ("plain text", "plain text"),
            ("first\nsecond\nlast", "last"),
            ("last\n\n\n", "last"),
            ("<b>bold</b>", "bold"),
            ("<a href='x'>link</a>", "link"),
            # Unclosed tags must not survive to be completed by later markup
            ("<img src=x onerror=alert(apiKey)", ""),
            ("text <script>evil", "text  evil"),
            ("<img src=x onerror=alert(1)\nafter", "after"),
            ("<div\n<span", ""),
            ("x" * 149, "x" * 149),
            ("x" * 150, "x" * 147 + "..."),
        ):
            assert postproc.get_last_line(txt) == expected, txt


class TestCleanupList:
    @pytest.mark.config({"cleanup_list": ["exe", "nzb"]})
    def test_cleanup_list_only_tracked_files(self, tmp_path):
        """Only files of the job may be removed, not other files in the same folder"""
        base_dir = str(tmp_path)
        job_files = [create_file(os.path.join(base_dir, f)) for f in ("job.mkv", "job.exe", "job.nzb")]
        # Files matching the cleanup list, but not part of the job
        unrelated_file = create_file(os.path.join(base_dir, "MyApplication", "fake.exe"))
        # Tracked files that no longer exist shouldn't cause problems
        gone_file = os.path.join(base_dir, "gone.exe")

        remaining_files = postproc.cleanup_list([*job_files, gone_file], base_dir, skip_nzb=False)

        assert remaining_files == [job_files[0], gone_file]
        assert os.path.exists(job_files[0])
        assert not os.path.exists(job_files[1])
        assert not os.path.exists(job_files[2])
        assert os.path.exists(unrelated_file)

    @pytest.mark.config({"cleanup_list": ["exe", "nzb"]})
    def test_cleanup_list_skip_nzb(self, tmp_path):
        """The nzb extension should be ignored when skip_nzb is set"""
        base_dir = str(tmp_path)
        job_files = [create_file(os.path.join(base_dir, f)) for f in ("job.exe", "job.nzb")]

        remaining_files = postproc.cleanup_list(job_files, base_dir, skip_nzb=True)

        assert remaining_files == [job_files[1]]
        assert not os.path.exists(job_files[0])
        assert os.path.exists(job_files[1])

    @pytest.mark.config({"cleanup_list": ["nfo"]})
    def test_cleanup_list_removes_empty_parent_dirs(self, tmp_path):
        """Directories left empty by the removed files are pruned, but never the base directory"""
        base_dir = str(tmp_path)
        job_file = create_file(os.path.join(base_dir, "sub", "deeper", "job.nfo"))
        # Unrelated empty directory should be left alone
        unrelated_dir = os.path.join(base_dir, "empty_dir")
        os.makedirs(unrelated_dir, exist_ok=True)

        assert postproc.cleanup_list([job_file], base_dir, skip_nzb=False) == []
        assert not os.path.exists(os.path.join(base_dir, "sub"))
        assert os.path.exists(unrelated_dir)
        assert os.path.exists(base_dir)

    @pytest.mark.config({"cleanup_list": ["images/*"]})
    def test_cleanup_list_path_patterns(self, tmp_path):
        """Path patterns are matched relative to the base directory"""
        base_dir = str(tmp_path)
        job_files = [create_file(os.path.join(base_dir, f)) for f in (os.path.join("images", "pic.jpg"), "pic.jpg")]

        remaining_files = postproc.cleanup_list(job_files, base_dir, skip_nzb=False)

        assert remaining_files == [job_files[1]]
        assert not os.path.exists(job_files[0])
        assert os.path.exists(job_files[1])

    @pytest.mark.config({"cleanup_list": []})
    def test_cleanup_list_disabled(self, tmp_path):
        """Without a cleanup list, nothing is removed"""
        base_dir = str(tmp_path)
        job_files = [create_file(os.path.join(base_dir, "job.exe"))]

        assert postproc.cleanup_list(job_files, base_dir, skip_nzb=False) == job_files
        assert os.path.exists(job_files[0])


class TestRemoveSamples:
    def test_remove_samples(self, tmp_path):
        """Only a folder left empty by its samples is removed, and samples stay when there is nothing else"""
        for case, files, kept in (
            ("with_movie", ("movie.mkv", "Sample/movie-sample.mkv"), ["movie.mkv", "unrelated"]),
            (
                "other_files",
                ("movie.mkv", "Sample/movie-sample.mkv", "Sample/a.txt"),
                ["Sample", "movie.mkv", "unrelated"],
            ),
            (
                "only_samples",
                ("movie-sample.mkv", "other-sample.mkv"),
                ["movie-sample.mkv", "other-sample.mkv", "unrelated"],
            ),
        ):
            base_dir = os.path.join(tmp_path, case)
            os.makedirs(os.path.join(base_dir, "unrelated"))
            for file in files:
                create_file(os.path.join(base_dir, file))
            postproc.remove_samples(base_dir)
            assert sorted(os.listdir(base_dir)) == kept, case
            assert not os.path.exists(os.path.join(base_dir, "Sample", "movie-sample.mkv")), case


class TestCollapseFolder:
    def test_rename_and_collapse_folder(self, tmp_path):
        """A single folder is taken out of the job folder, but a player needs that of a DVD"""
        for folder, renamed in (("Show", "file"), ("VIDEO_TS", "VIDEO_TS/file")):
            old, new = os.path.join(tmp_path, "_UNPACK_" + folder), os.path.join(tmp_path, "job_" + folder)
            file = create_file(os.path.join(old, folder, "file"))
            expected = os.path.join(new, *renamed.split("/"))
            assert postproc.rename_and_collapse_folder(old, new, [file]) == [expected]
            assert os.path.exists(expected)
            assert not os.path.exists(old)


class TestRemoveUnwantedFiles:
    @pytest.mark.config({"unwanted_extensions": ["exe"], "action_on_unwanted_extensions": 2})
    def test_only_tracked_files(self, tmp_path):
        """Only files of the job may be removed, not other files in the same folder"""
        job_files = [
            create_file(os.path.join(tmp_path, f)) for f in ("job.mkv", os.path.join("sub", "deeper", "job.exe"))
        ]
        unrelated_file = create_file(os.path.join(tmp_path, "MyApplication", "fake.exe"))
        # Tracked files that no longer exist shouldn't cause problems
        gone_file = os.path.join(tmp_path, "gone.exe")

        remaining_files = postproc.remove_unwanted_files(make_mock_nzo(), [*job_files, gone_file], str(tmp_path))

        assert remaining_files == ([job_files[0], gone_file], True)
        assert sorted(os.listdir(tmp_path)) == ["MyApplication", "job.mkv"]
        assert os.path.exists(unrelated_file)

    def test_action(self, tmp_path):
        unwanted = "Aborted, unwanted extension detected"
        for case, (extensions, mode, action, override, earlier, left, failed, fail_msg) in enumerate(
            (
                (["exe"], 0, 0, 0, "", ["job", "job.exe", "job.mkv"], False, ""),
                ([], 0, 2, 0, "", ["job", "job.exe", "job.mkv"], False, ""),
                (["iso"], 0, 2, 0, "", ["job", "job.exe", "job.mkv"], False, ""),
                # The user resumed a job that was paused for its unwanted extension
                (["exe"], 0, 2, 2, "", ["job", "job.exe", "job.mkv"], False, ""),
                # Pausing is no longer possible
                (["exe"], 0, 1, 0, "", ["job", "job.mkv"], False, ""),
                (["exe"], 0, 2, 0, "", ["job", "job.mkv"], True, unwanted),
                (["exe"], 0, 2, 0, "Earlier failure", ["job", "job.mkv"], True, "Earlier failure"),
                # Everything that is not listed is unwanted, except files without an extension
                (["mkv", "srt"], 1, 2, 0, "", ["job", "job.mkv"], True, unwanted),
            )
        ):
            sabnzbd.cfg.unwanted_extensions.set(extensions)
            sabnzbd.cfg.unwanted_extensions_mode.set(mode)
            sabnzbd.cfg.action_on_unwanted_extensions.set(action)
            base_dir = os.path.join(tmp_path, str(case))
            files = [create_file(os.path.join(base_dir, f)) for f in ("job", "job.exe", "job.mkv")]
            nzo = make_mock_nzo(unwanted_ext=override, fail_msg=earlier)

            remaining = [os.path.join(base_dir, f) for f in left]
            assert postproc.remove_unwanted_files(nzo, files, base_dir) == (remaining, failed), case
            assert sorted(os.listdir(base_dir)) == left, case
            assert nzo.fail_msg == fail_msg, case
            # Shown to the user only when something was removed
            assert nzo.set_unpack_info.called is (len(left) == 2), case

    @pytest.mark.config({"unwanted_extensions": ["exe"], "action_on_unwanted_extensions": 2})
    def test_after_deobfuscate(self, tmp_path):
        """An extensionless executable only gets its extension from deobfuscation,
        so it must be caught by the check that runs after the files were renamed"""
        # Start of a DOS/PE header, enough for the content to be recognized as an executable
        exe_content = bytes.fromhex("4d5a90000300000004000000ffff0000") + bytes(240) + b"PE" + bytes(2)
        job_files = [
            create_file(os.path.join(tmp_path, f), exe_content) for f in ("Obfuscated_Job", "Obfuscated_Job.mkv")
        ]
        nzo = make_mock_nzo(final_name="TestDownload", unwanted_ext=0)
        assert postproc.remove_unwanted_files(nzo, job_files, str(tmp_path)) == (job_files, False)

        newfiles = deobfuscate(nzo, job_files, nzo.final_name)
        assert sorted(newfiles) == sorted([job_files[0] + ".exe", job_files[1]])

        assert postproc.remove_unwanted_files(nzo, newfiles, str(tmp_path)) == ([job_files[1]], True)
        assert os.listdir(tmp_path) == ["Obfuscated_Job.mkv"]


class TestNzbOnlyDownload:
    def test_process_nzb_only_download(self, tmp_path):
        nzo = make_mock_nzo(
            final_name="Job", pp=2, script="script.py", cat="tv", url="http://example.com/test.nzb", priority=1
        )
        for case, files, names in (
            ("single", ["test.nzb"], ["Job"]),
            ("multiple", ["first.nzb", "second.nzb"], ["Job - first.nzb", "Job - second.nzb"]),
            ("mixed", ["a.nzb", "readme.txt"], None),
            ("empty", [], None),
        ):
            workdir = os.path.join(tmp_path, case)
            os.mkdir(workdir)
            paths = [create_file(os.path.join(workdir, file)) for file in files]
            with mock.patch("sabnzbd.postproc.process_single_nzb") as process_single_nzb:
                result = postproc.process_nzb_only_download(workdir, nzo)

            assert (sorted(result) if result else result) == (paths if names else None), case
            settings = {
                "pp": 2,
                "script": "script.py",
                "cat": "tv",
                "url": "http://example.com/test.nzb",
                "priority": 1,
            }
            process_single_nzb.assert_has_calls(
                [
                    mock.call(file, path, nzbname=name, dup_check=False, **settings)
                    for file, path, name in zip(files, paths, names or [])
                ],
                any_order=True,
            )
            assert process_single_nzb.call_count == len(names or []), case


class TestParring:
    @pytest.mark.parametrize("bytes_missing, verified", [(0, True), (1000, False)])
    def test_missing_articles_without_par2_are_not_verified(self, tmp_path, bytes_missing, verified):
        # Otherwise a Retry skips the stored NZB and accepts the incomplete files
        nzo = make_mock_nzo(admin_path=str(tmp_path), download_path=str(tmp_path), bytes_missing=bytes_missing)
        nzo.sub_directories.return_value = []
        nzo.on_disk.return_value = {}
        assert postproc.parring(nzo) == (False, False)
        assert load_data(VERIFIED_FILE, str(tmp_path)) == {"": verified}

    @pytest.mark.parametrize("direct_write", [True, False])
    def test_saves_the_articles_on_disk_for_a_retry(self, tmp_path, direct_write):
        sabnzbd.cfg.direct_write.set(direct_write)
        save_data({"done": True, "failed": False}, VERIFIED_FILE, str(tmp_path))
        nzo = mock.Mock(admin_path=str(tmp_path), download_path=str(tmp_path), finished_files=[], extrapars={})
        nzo.sub_directories.return_value = []
        nzo.on_disk.return_value = {"file.bin": [True, False]}
        with mock.patch("sabnzbd.postproc.rar_renamer"):
            assert postproc.parring(nzo) == (False, False)
        assert load_data(ONDISK_FILE, str(tmp_path)) == (ONDISK_VERSION, {"file.bin": [True, False]})

    def test_without_par2_the_rars_are_verified(self, tmp_path):
        volumes = write_rar_set(tmp_path)
        nzo = make_mock_nzo(admin_path=str(tmp_path), download_path=str(tmp_path), pp_active=True)
        nzo.sub_directories.return_value = []
        nzo.on_disk.return_value = {}
        damage(volumes[2])
        assert postproc.parring(nzo) == (True, False)
        assert load_data(VERIFIED_FILE, str(tmp_path)) == {"": False}

    @staticmethod
    def _parring(tmp_path, results: dict[str, tuple[bool, bool]], aborted_set: str = ""):
        """Run parring() with the given par2_repair() results, aborting the job during one of the sets"""
        nzo = make_mock_nzo(
            admin_path=str(tmp_path),
            download_path=str(tmp_path),
            finished_files=[],
            extrapars={setname: [] for setname in results},
            pp_active=True,
        )
        nzo.sub_directories.return_value = []
        nzo.on_disk.return_value = {}

        def par2_repair(nzo, setname):
            if setname == aborted_set:
                nzo.pp_active = False
            return results[setname]

        with (
            mock.patch("sabnzbd.postproc.par2_repair", side_effect=par2_repair) as mock_repair,
            mock.patch("sabnzbd.postproc.rar_renamer"),
            mock.patch.object(sabnzbd, "NzbQueue", create=True) as mock_queue,
            mock.patch.object(sabnzbd, "Downloader", create=True),
        ):
            result = postproc.parring(nzo)
        return nzo, result, [call.args[1] for call in mock_repair.call_args_list], mock_queue

    def test_a_set_that_needs_more_blocks_sends_the_job_back(self, tmp_path):
        nzo, result, _, mock_queue = self._parring(tmp_path, {"first": (False, True), "second": (True, False)})
        assert result == (True, True)
        mock_queue.add.assert_called_once_with(nzo)
        assert nzo.status == Status.FETCHING
        assert load_data(VERIFIED_FILE, str(tmp_path)) == {"first": True, "second": False}

    def test_abort_after_another_set_needs_more_blocks(self, tmp_path):
        _, result, _, mock_queue = self._parring(
            tmp_path, {"first": (True, False), "second": (False, False)}, aborted_set="second"
        )
        mock_queue.add.assert_not_called()
        assert result == (True, False)

    def test_abort_leaves_the_remaining_sets_for_a_retry(self, tmp_path):
        _, result, repaired, _ = self._parring(
            tmp_path, {"first": (False, True), "second": (False, True), "third": (False, True)}, aborted_set="second"
        )
        assert result == (True, False)
        assert repaired == ["first", "second"]
        assert load_data(VERIFIED_FILE, str(tmp_path)) == {"first": True, "second": False}


class TestProcessJobMissingArticles:
    """Verdict of process_job for jobs that finished downloading with missing articles"""

    @staticmethod
    def _make_nzo(bytes_missing: int, extrapars: dict, unpack: bool = False) -> mock.Mock:
        nzo = make_mock_nzo(
            bytes=10000,
            bytes_missing=bytes_missing,
            bad_articles=1 if bytes_missing else 0,
            extrapars=extrapars,
            repair=True,
            unpack=unpack,
            script="",
            final_name="test_job",
            pp_active=True,
        )
        nzo.check_availability_ratio = functools.partial(NzbObject.check_availability_ratio, nzo)
        return nzo

    @staticmethod
    def _process_job(
        nzo: mock.Mock,
        rars: list[str] = (),
        unpack_error: int = 0,
        re_add: bool = False,
        aborted_in: str = "",
        left_over: str = "",
    ) -> dict[str, mock.Mock]:
        file_sorter = mock.Mock()
        file_sorter.sorter_active = False
        with (
            mock.patch.multiple(
                "sabnzbd.postproc",
                globber=mock.DEFAULT,
                parring=mock.DEFAULT,
                build_filelists=mock.DEFAULT,
                unpacker=mock.DEFAULT,
                remove_unwanted_files=mock.DEFAULT,
                sanitize_files=mock.DEFAULT,
                fix_unix_encoding=mock.DEFAULT,
                prepare_extraction_path=mock.DEFAULT,
                listdir_full=mock.DEFAULT,
                move_to_path=mock.DEFAULT,
                set_permissions=mock.DEFAULT,
                cleanup_list=mock.DEFAULT,
                process_nzb_only_download=mock.DEFAULT,
                one_file_or_folder=mock.DEFAULT,
                remove_samples=mock.DEFAULT,
                deobfuscate=mock.DEFAULT,
                make_script_path=mock.DEFAULT,
                try_alt_nzb=mock.DEFAULT,
                notifier=mock.DEFAULT,
                emailer=mock.DEFAULT,
                history_updated=mock.DEFAULT,
            ) as mocks,
            mock.patch.object(sabnzbd, "NzbQueue", create=True),
            mock.patch.object(sabnzbd, "db_pool", create=True),
        ):
            mocks["globber"].return_value = ["file_one", "file_two"]
            mocks["parring"].return_value = (False, re_add)
            mocks["build_filelists"].return_value = ([], list(rars), [], [], [])
            mocks["unpacker"].return_value = (unpack_error, [])
            if aborted_in:
                mocks[aborted_in].side_effect = lambda *_: setattr(nzo, "pp_active", False) or mock.DEFAULT
            mocks["remove_unwanted_files"].return_value = ([], False)
            mocks["prepare_extraction_path"].return_value = (
                os.path.join(SAB_CACHE_DIR, "_UNPACK_test_job"),
                os.path.join(SAB_CACHE_DIR, "test_job"),
                file_sorter,
                False,
                None,
            )
            mocks["listdir_full"].return_value = [left_over] if left_over else []
            mocks["move_to_path"].return_value = (False, None)
            mocks["cleanup_list"].return_value = []
            mocks["process_nzb_only_download"].return_value = None
            mocks["make_script_path"].return_value = None
            mocks["one_file_or_folder"].return_value = os.path.join(SAB_CACHE_DIR, "test_job")
            postproc.process_job(nzo)
        return mocks

    def test_missing_articles_without_par2_is_failed(self):
        nzo = self._make_nzo(bytes_missing=1000, extrapars={})
        self._process_job(nzo)
        assert nzo.status == Status.FAILED
        assert nzo.fail_msg

    def test_single_missing_article_without_par2_is_failed(self):
        # MAX_BAD_ARTICLES does not apply, nothing else would detect the damage in a non-archive file
        nzo = self._make_nzo(bytes_missing=1, extrapars={}, unpack=True)
        mocks = self._process_job(nzo)
        assert nzo.status == Status.FAILED
        assert nzo.fail_msg
        mocks["unpacker"].assert_not_called()

    def test_missing_articles_without_repair_saves_the_articles_on_disk_for_a_retry(self, tmp_path):
        nzo = self._make_nzo(bytes_missing=1000, extrapars={})
        nzo.repair = False
        nzo.admin_path = str(tmp_path)
        nzo.on_disk.return_value = {"file.bin": [True, False]}
        mocks = self._process_job(nzo)
        mocks["parring"].assert_not_called()
        assert nzo.status == Status.FAILED
        assert load_data(ONDISK_FILE, str(tmp_path)) == (ONDISK_VERSION, {"file.bin": [True, False]})

    @pytest.mark.parametrize("repair", [True, False])
    def test_an_aborted_download_saves_the_articles_on_disk_for_a_retry(self, tmp_path, repair):
        nzo = self._make_nzo(bytes_missing=1000, extrapars={})
        nzo.repair = repair
        nzo.fail_msg = "Aborted, cannot be completed"
        nzo.admin_path = str(tmp_path)
        nzo.on_disk.return_value = {"file.bin": [True, False]}
        mocks = self._process_job(nzo)
        mocks["parring"].assert_not_called()
        assert nzo.status == Status.FAILED
        assert load_data(ONDISK_FILE, str(tmp_path)) == (ONDISK_VERSION, {"file.bin": [True, False]})

    def test_missing_articles_without_par2_with_rars_is_left_to_unpack(self):
        nzo = self._make_nzo(bytes_missing=1000, extrapars={}, unpack=True)
        mocks = self._process_job(nzo, rars=["test_job.rar"])
        mocks["unpacker"].assert_called_once()
        assert nzo.status == Status.COMPLETED
        assert not nzo.fail_msg

    def test_missing_articles_without_par2_with_rars_fails_when_unpack_fails(self):
        nzo = self._make_nzo(bytes_missing=1000, extrapars={}, unpack=True)
        mocks = self._process_job(nzo, rars=["test_job.rar"], unpack_error=1)
        mocks["unpacker"].assert_called_once()
        assert nzo.status == Status.FAILED

    def test_missing_articles_without_par2_with_rars_is_failed_without_unpack(self):
        nzo = self._make_nzo(bytes_missing=1000, extrapars={})
        self._process_job(nzo, rars=["test_job.rar"])
        assert nzo.status == Status.FAILED
        assert nzo.fail_msg

    def test_a_job_that_cannot_be_moved_keeps_its_files(self):
        nzo = self._make_nzo(bytes_missing=0, extrapars={})
        self._process_job(nzo, left_over=os.path.join(SAB_CACHE_DIR, "show.mkv"))
        assert nzo.status == Status.FAILED
        nzo.purge_data.assert_called_once_with(delete_all_data=False)

    def test_missing_articles_with_par2_is_completed(self):
        # Repair either succeeded or par_error already failed the job
        nzo = self._make_nzo(bytes_missing=1000, extrapars={"test_job": []})
        self._process_job(nzo)
        assert nzo.status == Status.COMPLETED
        assert not nzo.fail_msg

    def test_a_job_readded_for_more_par2_keeps_its_repair_session(self):
        nzo = self._make_nzo(bytes_missing=1000, extrapars={"test_job": []})
        session = mock.Mock()
        nzo.par2_sessions = {"test_job": session}
        self._process_job(nzo, re_add=True)
        assert nzo.par2_sessions == {"test_job": session}
        session.close.assert_not_called()

    def test_a_finished_job_releases_its_repair_session(self):
        nzo = self._make_nzo(bytes_missing=1000, extrapars={"test_job": []})
        session = mock.Mock()
        nzo.par2_sessions = {"test_job": session}
        self._process_job(nzo)
        assert nzo.par2_sessions == {}
        session.close.assert_called_once()

    def test_no_missing_articles_without_par2_is_completed(self):
        nzo = self._make_nzo(bytes_missing=0, extrapars={})
        self._process_job(nzo)
        assert nzo.status == Status.COMPLETED
        assert not nzo.fail_msg

    def test_missing_articles_without_par2_is_completed_when_unsafe(self):
        nzo = self._make_nzo(bytes_missing=1000, extrapars={})
        with mock.patch.object(sabnzbd.cfg.safe_postproc, "get", return_value=False):
            self._process_job(nzo)
        assert nzo.status == Status.COMPLETED
        assert not nzo.fail_msg

    @pytest.mark.parametrize("aborted_in", ["parring", "unpacker"])
    @pytest.mark.config({"safe_postproc": False})
    def test_an_aborted_job_is_kept_for_a_retry_when_unsafe(self, aborted_in):
        nzo = self._make_nzo(bytes_missing=0, extrapars={"test_job": []}, unpack=True)
        mocks = self._process_job(nzo, aborted_in=aborted_in)
        assert mocks["unpacker"].called == (aborted_in == "unpacker")
        mocks["cleanup_list"].assert_not_called()
        nzo.purge_data.assert_called_once_with(delete_all_data=False)
        assert nzo.status == Status.FAILED
        assert nzo.fail_msg == "Post-processing was aborted"
