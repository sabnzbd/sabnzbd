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
tests.test_directunpacker - Direct Unpack through rars, fed volumes as they are assembled
"""

import os
import random
import time
import types
import unicodedata
from typing import Optional
from unittest import mock

import pytest
import rars

import sabnzbd
import sabnzbd.cfg
from sabnzbd import directunpacker, newsunpack, postproc
from sabnzbd.constants import Status
from sabnzbd.filesystem import clip_path
from sabnzbd.par2file import FilePar2Info
from tests.testhelper import create_file, make_mock_nzo, wait_for


def write_set(
    directory: str,
    setname: str,
    members: dict[str, bytes],
    fmt: str = "rar50",
    password: Optional[str] = None,
    directories: tuple[str, ...] = (),
) -> list[str]:
    builder = rars.RarBuilder(version=fmt, level=0, volume_size=16384, password=password)
    for name in directories:
        builder.add_directory(name)
    for name, data in members.items():
        builder.add_bytes(data, name)
    os.makedirs(directory, exist_ok=True)
    first = f"{setname}.rar"
    if fmt == "rar50":
        first = f"{setname}.part01.rar"
    return [os.fspath(volume) for volume in builder.write(os.path.join(directory, first))]


def read_file(path: str) -> bytes:
    with open(path, "rb") as file:
        return file.read()


class Job:
    """Stands in for the assembler finishing one volume after another"""

    def __init__(self, tmp_path, monkeypatch, flat_unpack: bool = False):
        self.made = os.path.join(tmp_path, "made")
        self.incoming = os.path.join(tmp_path, "incoming")
        os.mkdir(self.incoming)
        self.extraction_path = os.path.join(tmp_path, "complete")
        os.mkdir(self.extraction_path)
        self.nzo = make_mock_nzo(
            download_path=self.incoming,
            final_name="job",
            unpack=True,
            first_articles=[],
            finished_files=[],
            removed_from_queue=False,
        )
        monkeypatch.setattr(
            directunpacker,
            "cfg",
            mock.Mock(
                **{
                    "direct_unpack.return_value": True,
                    "direct_unpack_tested.return_value": True,
                    "direct_unpack_threads.return_value": 3,
                    "flat_unpack.return_value": flat_unpack,
                    "overwrite_files.return_value": False,
                }
            ),
        )
        self.nzo.unpack_dir_info = (self.extraction_path, self.extraction_path, None, flat_unpack, None)
        monkeypatch.setattr(directunpacker, "ACTIVE_UNPACKERS", [])
        self.unpacker = directunpacker.DirectUnpacker(self.nzo)

    def queue(self, volumes: list[str]):
        for volume in volumes:
            nzf = types.SimpleNamespace(filename=os.path.basename(volume), assembled=False)
            self.nzo.files.append(nzf)

    def assemble(self, volume: str):
        nzf = next(nzf for nzf in self.nzo.files if nzf.filename == os.path.basename(volume))
        os.replace(volume, os.path.join(self.incoming, nzf.filename))
        nzf.assembled = True
        self.nzo.files.remove(nzf)
        self.nzo.finished_files.append(nzf)
        self.nzo.add_to_direct_unpacker(nzf)

    def finish(self):
        self.nzo.removed_from_queue = True
        with self.unpacker.next_file_lock:
            self.unpacker.next_file_lock.notify()
        self.unpacker.join(timeout=10)
        assert not self.unpacker.is_alive()

    def stop(self):
        if self.unpacker.is_alive():
            self.unpacker.killed = True
            if cancellation := self.unpacker.cancellation:
                cancellation.cancel()
            with self.unpacker.next_file_lock:
                self.unpacker.next_file_lock.notify()
            self.unpacker.join(timeout=10)


@pytest.fixture
def make_job(tmp_path, monkeypatch):
    jobs = []

    def make(flat_unpack: bool = False) -> Job:
        job_path = os.path.join(tmp_path, str(len(jobs)))
        os.mkdir(job_path)
        job = Job(job_path, monkeypatch, flat_unpack)
        job.nzo.add_to_direct_unpacker = job.unpacker.add
        jobs.append(job)
        return job

    yield make
    for job in jobs:
        job.stop()


@pytest.fixture
def job(make_job):
    return make_job()


class TestDirectUnpacker:
    PAYLOAD = random.Random(7).randbytes(100_000)

    def test_extracts_while_volumes_arrive(self, job):
        volumes = write_set(job.made, "show", {"dir/show.mkv": self.PAYLOAD, "show.nfo": b"nfo"}, password="secret")
        assert len(volumes) > 3
        job.nzo.password = "secret"
        job.queue(volumes)

        for volume in volumes:
            job.assemble(volume)
            # The extraction has to be waiting on the next volume, not on the whole set
            wait_for(lambda: job.unpacker.cur_volume >= volumes.index(volume) + 1)
        job.finish()

        assert read_file(os.path.join(job.extraction_path, "dir", "show.mkv")) == self.PAYLOAD
        assert read_file(os.path.join(job.extraction_path, "show.nfo")) == b"nfo"
        assert os.path.join(job.extraction_path, "dir", "show.mkv") in job.unpacker.take_finished_set(volumes)
        assert job.nzo.correct_password == "secret"

    @pytest.mark.parametrize("fmt", ["rar29", "rar20"])
    def test_extracts_old_style_volume_names(self, job, fmt):
        volumes = write_set(job.made, "show", {"show.mkv": self.PAYLOAD}, fmt=fmt)
        assert [os.path.basename(v) for v in volumes[:3]] == ["show.rar", "show.r00", "show.r01"]
        job.queue(volumes)
        for volume in volumes:
            job.assemble(volume)
        job.finish()
        assert read_file(os.path.join(job.extraction_path, "show.mkv")) == self.PAYLOAD

    def test_moves_on_to_the_next_set(self, job):
        first = write_set(os.path.join(job.made, "a"), "first", {"first.bin": self.PAYLOAD})
        second = write_set(os.path.join(job.made, "b"), "second", {"second.bin": self.PAYLOAD[::-1]})
        job.queue(first + second)
        for volume in first + second:
            job.assemble(volume)
        job.finish()
        assert read_file(os.path.join(job.extraction_path, "first.bin")) == self.PAYLOAD
        assert read_file(os.path.join(job.extraction_path, "second.bin")) == self.PAYLOAD[::-1]

    def test_skips_a_rar_file_without_a_rar_name(self, job):
        first = write_set(os.path.join(job.made, "a"), "first", {"first.bin": self.PAYLOAD})
        unnamed = os.path.join(job.made, "0123456789abcdef")
        os.replace(write_set(os.path.join(job.made, "b"), "unnamed", {"unnamed.bin": b"data"})[0], unnamed)
        second = write_set(os.path.join(job.made, "c"), "second", {"second.bin": self.PAYLOAD[::-1]})
        volumes = [*first, unnamed, *second]
        job.queue(volumes)
        for volume in volumes:
            job.assemble(volume)
        wait_for(lambda: len(job.unpacker.finished_sets) == 2)

        job.unpacker.abort()
        job.unpacker.join(timeout=10)

        assert not job.unpacker.is_alive()
        assert not os.path.exists(job.extraction_path)

    def test_reads_volumes_finished_before_it_existed(self, job):
        """After a restart the job has finished files and no DirectUnpacker"""
        volumes = write_set(job.made, "show", {"show.mkv": self.PAYLOAD})
        job.queue(volumes)
        job.nzo.add_to_direct_unpacker = mock.Mock()
        for volume in volumes[:3]:
            job.assemble(volume)

        job.unpacker = directunpacker.DirectUnpacker(job.nzo)
        job.nzo.add_to_direct_unpacker = job.unpacker.add
        for volume in volumes[3:]:
            job.assemble(volume)
        job.finish()
        assert read_file(os.path.join(job.extraction_path, "show.mkv")) == self.PAYLOAD

    def test_has_work_while_running_and_once_a_set_is_unpacked(self, job):
        volumes = write_set(job.made, "show", {"show.mkv": self.PAYLOAD})
        job.queue(volumes)
        assert not job.unpacker.has_work

        for volume in volumes[:3]:
            job.assemble(volume)
        assert job.unpacker.has_work

        for volume in volumes[3:]:
            job.assemble(volume)
        job.finish()
        assert job.unpacker.has_work

    def test_abort_while_waiting_for_a_volume_removes_the_output(self, job):
        volumes = write_set(job.made, "show", {"show.mkv": self.PAYLOAD})
        job.queue(volumes)
        for volume in volumes[:3]:
            job.assemble(volume)
        wait_for(lambda: job.unpacker.cur_volume == 3)

        job.unpacker.abort()
        job.unpacker.join(timeout=10)

        assert not job.unpacker.is_alive()
        assert not job.unpacker.has_work
        assert not os.path.exists(job.extraction_path)

    def test_does_not_start_when_it_cannot_finish(self, job):
        volumes = write_set(job.made, "show", {"show.mkv": self.PAYLOAD})
        job.queue(volumes)
        for attribute, blocked, usable in (
            ("first_articles", [mock.Mock()], []),
            ("bad_articles", 1, 0),
            ("unpack", False, True),
        ):
            setattr(job.nzo, attribute, blocked)
            job.assemble(volumes.pop(0))
            assert not job.unpacker.is_alive(), attribute
            setattr(job.nzo, attribute, usable)

        job.assemble(volumes.pop(0))
        assert job.unpacker.is_alive()

    def test_progress_and_cancellation(self, job):
        volumes = write_set(job.made, "show", {"show.mkv": self.PAYLOAD})
        job.queue(volumes)
        assert job.unpacker.cancellation is None
        for volume in volumes[:3]:
            job.assemble(volume)
        wait_for(lambda: job.unpacker.get_formatted_stats() == "03/%02d" % len(volumes))
        for volume in volumes[3:]:
            job.assemble(volume)
        job.finish()
        assert job.unpacker.cancellation is None

    def test_wait_ends_a_set_that_misses_a_volume(self, job):
        volumes = write_set(job.made, "show", {"show.mkv": self.PAYLOAD})
        job.queue(volumes)
        for volume in volumes[:-1]:
            job.assemble(volume)
        assert job.unpacker.is_alive()

        job.nzo.pp_active = True
        job.unpacker.wait()

        assert not job.unpacker.is_alive()
        assert not job.unpacker.has_work

    def test_wait_aborts_when_it_is_stuck(self, job, monkeypatch):
        volumes = write_set(job.made, "show", {"show.mkv": self.PAYLOAD})
        job.queue(volumes)
        for volume in volumes[:3]:
            job.assemble(volume)
        wait_for(lambda: job.unpacker.cur_volume == 3)

        # Without this every round takes 2 seconds
        monkeypatch.setattr(job.unpacker, "join", lambda timeout=None: time.sleep(0.001))
        job.unpacker.wait()

        assert not job.unpacker.is_alive()
        assert not os.path.exists(job.extraction_path)

    def test_abort_before_it_started_leaves_the_extraction_folder(self, job):
        """Post-processing unpacks there itself when there were too many DirectUnpackers"""
        directunpacker.cfg.direct_unpack_threads.return_value = 0
        volumes = write_set(job.made, "show", {"show.mkv": self.PAYLOAD})
        job.queue(volumes)
        for volume in volumes:
            job.assemble(volume)
        unpacked = create_file(os.path.join(job.extraction_path, "show.mkv"))

        job.unpacker.abort()

        assert not job.unpacker.is_alive()
        assert os.path.exists(unpacked)

    def test_missing_volume_fails_once_post_processing_starts(self, job):
        volumes = write_set(job.made, "show", {"show.mkv": self.PAYLOAD})
        job.queue(volumes)
        for volume in volumes[:2] + volumes[3:]:
            job.assemble(volume)
        wait_for(lambda: job.unpacker.cur_volume == 2)

        job.nzo.pp_active = True
        with job.unpacker.next_file_lock:
            job.unpacker.next_file_lock.notify()
        job.unpacker.join(timeout=10)

        assert not job.unpacker.is_alive()
        assert not job.unpacker.has_work
        assert not os.path.exists(job.extraction_path)

    def test_wrong_password_aborts(self, job):
        volumes = write_set(job.made, "show", {"show.mkv": self.PAYLOAD}, password="right")
        job.nzo.password = "wrong"
        job.queue(volumes)
        for volume in volumes:
            job.assemble(volume)
        job.unpacker.join(timeout=10)
        assert not job.unpacker.has_work
        assert not os.path.exists(job.extraction_path)

    def test_flat_unpack_moves_files_to_the_root(self, make_job):
        job = make_job(flat_unpack=True)
        volumes = write_set(job.made, "show", {"deep/er/show.mkv": self.PAYLOAD})
        job.queue(volumes)
        for volume in volumes:
            job.assemble(volume)
        job.finish()
        assert sorted(os.listdir(job.extraction_path)) == ["show.mkv"]
        assert job.unpacker.take_finished_set(volumes) == [os.path.join(job.extraction_path, "show.mkv")]

    def test_abort_flat_unpack_removes_the_first_volume_members(self, make_job):
        job = make_job(flat_unpack=True)
        job.nzo.password = "secret"
        volumes = write_set(
            job.made,
            "show",
            {"show.nfo": b"nfo", "deep/show.mkv": self.PAYLOAD},
            password="secret",
            directories=("empty",),
        )
        job.queue(volumes)
        for volume in volumes[:3]:
            job.assemble(volume)
        wait_for(lambda: job.unpacker.cur_volume == 3)
        with open(os.path.join(job.extraction_path, "other.txt"), "wb") as file:
            file.write(b"other")

        job.unpacker.abort()
        job.unpacker.join(timeout=10)

        assert not job.unpacker.is_alive()
        assert sorted(os.listdir(job.extraction_path)) == ["other.txt"]

    @pytest.mark.parametrize("overwrite", [False, True])
    def test_follows_the_overwrite_setting_in_a_shared_folder(self, make_job, overwrite):
        job = make_job(flat_unpack=True)
        directunpacker.cfg.overwrite_files.return_value = overwrite
        existing = create_file(os.path.join(job.extraction_path, "show.mkv"), b"other job")
        volumes = write_set(job.made, "show", {"show.mkv": self.PAYLOAD})
        job.queue(volumes)
        for volume in volumes:
            job.assemble(volume)
        job.finish()

        if overwrite:
            assert os.listdir(job.extraction_path) == ["show.mkv"]
            assert read_file(existing) == self.PAYLOAD
        else:
            assert sorted(os.listdir(job.extraction_path)) == ["show(1).mkv", "show.mkv"]
            assert read_file(existing) == b"other job"
            assert read_file(os.path.join(job.extraction_path, "show(1).mkv")) == self.PAYLOAD

    def test_abort_leaves_an_existing_file_in_a_shared_folder(self, make_job):
        job = make_job(flat_unpack=True)
        existing = create_file(os.path.join(job.extraction_path, "show.mkv"), b"other job")
        volumes = write_set(job.made, "show", {"show.mkv": self.PAYLOAD})
        job.queue(volumes)
        for volume in volumes[:3]:
            job.assemble(volume)
        wait_for(lambda: job.unpacker.cur_volume == 3)

        job.unpacker.abort()
        job.unpacker.join(timeout=10)

        assert os.listdir(job.extraction_path) == ["show.mkv"]
        assert read_file(existing) == b"other job"


class TestHandOver:
    """Post-processing takes a finished set instead of extracting it again"""

    PAYLOAD = random.Random(7).randbytes(100_000)

    def _direct_unpack(self, job: Job, setname: str = "show") -> list[str]:
        """Unpack a set completely, returns the volumes in the download folder"""
        volumes = write_set(os.path.join(job.made, setname), setname, {"%s.mkv" % setname: self.PAYLOAD})
        job.queue(volumes)
        for volume in volumes:
            job.assemble(volume)
        job.finish()
        return [os.path.join(job.incoming, os.path.basename(volume)) for volume in volumes]

    @staticmethod
    def _rar_unpack(job: Job, volumes: list[str]) -> tuple[list[str], bool]:
        """Returns the unpacked files and if a set was extracted for them"""
        with mock.patch.object(newsunpack, "rar_extract", return_value=(0, ["extracted.mkv"], [])) as rar_extract:
            fail, newfiles = newsunpack.rar_unpack(job.nzo, job.extraction_path, False, volumes)
        assert not fail
        return newfiles, rar_extract.called

    @pytest.fixture
    def complete_dir(self, tmp_path, monkeypatch) -> str:
        """Let the job choose its own extraction folder"""
        path = os.path.join(tmp_path, "sabnzbd_complete")
        os.mkdir(path)
        monkeypatch.setattr(sabnzbd.cfg.complete_dir, "get_path", lambda: path)
        monkeypatch.setattr(sabnzbd.cfg.deobfuscate_final_filenames, "get", lambda: False)
        return path

    @staticmethod
    def _process_job(job: Job, par_error: bool = False, re_add: bool = False, crash: bool = False) -> list[bool]:
        """Post-process with a stubbed repair, returns if Direct Unpack still ran when that was called"""
        running = []

        def parring(_nzo) -> tuple[bool, bool]:
            running.append(job.unpacker.is_alive())
            if crash:
                raise RuntimeError
            return par_error, re_add

        nzo = job.nzo
        nzo.pp_active = nzo.repair = nzo.delete = True
        nzo.sub_directories.return_value = set()
        nzo.purge_data.side_effect = lambda delete_all_data: job.unpacker.abort()
        with (
            mock.patch.multiple(
                postproc,
                parring=parring,
                try_alt_nzb=mock.DEFAULT,
                notifier=mock.DEFAULT,
                history_updated=mock.DEFAULT,
            ),
            mock.patch.object(sabnzbd, "NzbQueue", create=True),
            mock.patch.object(sabnzbd, "db_pool", create=True),
        ):
            postproc.process_job(nzo)
        return running

    @pytest.mark.parametrize("folder_rename", [True, False])
    def test_completed_job_keeps_what_was_unpacked(self, job, complete_dir, monkeypatch, folder_rename):
        monkeypatch.setattr(sabnzbd.cfg.folder_rename, "get", lambda: folder_rename)
        job.nzo.unpack_dir_info = None
        self._direct_unpack(job)
        with mock.patch.object(newsunpack, "rar_extract") as rar_extract:
            self._process_job(job)

        assert job.nzo.status == Status.COMPLETED
        assert not rar_extract.called
        assert os.listdir(complete_dir) == ["job"]
        assert os.listdir(os.path.join(complete_dir, "job")) == ["show.mkv"]
        assert read_file(os.path.join(complete_dir, "job", "show.mkv")) == self.PAYLOAD

    def test_completed_job_keeps_a_set_that_was_not_recognised(self, job, complete_dir, monkeypatch):
        """The files stay when the volumes got another name and the set is extracted again"""
        monkeypatch.setattr(sabnzbd.cfg.folder_rename, "get", lambda: False)
        job.nzo.unpack_dir_info = None
        volumes = self._direct_unpack(job)
        for index, volume in enumerate(volumes, start=1):
            os.rename(volume, os.path.join(job.incoming, "renamed.part%02d.rar" % index))
        self._process_job(job)

        assert job.nzo.status == Status.COMPLETED
        assert "show.mkv" in os.listdir(os.path.join(complete_dir, "job"))

    @pytest.mark.parametrize("folder_rename", [True, False])
    @pytest.mark.parametrize("result", [{"par_error": True}, {"crash": True}])
    def test_job_that_fails_before_unpacking_only_keeps_its_volumes(
        self, job, complete_dir, monkeypatch, folder_rename, result
    ):
        monkeypatch.setattr(sabnzbd.cfg.folder_rename, "get", lambda: folder_rename)
        job.nzo.unpack_dir_info = None
        volumes = self._direct_unpack(job)
        self._process_job(job, **result)

        assert job.nzo.status == Status.FAILED
        assert os.listdir(complete_dir) == []
        assert all(os.path.exists(volume) for volume in volumes)

    def test_failed_job_that_cannot_be_renamed_still_runs_the_script(self, job, complete_dir):
        job.nzo.unpack_dir_info = None
        self._direct_unpack(job)
        with (
            mock.patch.object(postproc, "unpacker", return_value=(1, [])),
            mock.patch.object(postproc, "rename_and_collapse_folder", side_effect=OSError),
            mock.patch.object(postproc, "make_script_path", return_value="script"),
            mock.patch.object(postproc, "external_processing", return_value=("", 0)) as external_processing,
        ):
            self._process_job(job)

        assert job.nzo.status == Status.FAILED
        assert os.listdir(complete_dir) == ["_UNPACK_job"]
        assert clip_path(external_processing.call_args.args[2]) == os.path.join(complete_dir, "_UNPACK_job")

    def test_failed_job_keeps_every_file_in_a_shared_folder(self, make_job):
        job = make_job(flat_unpack=True)
        other = create_file(os.path.join(job.extraction_path, "other.mkv"))
        self._direct_unpack(job, "first")
        assert sorted(os.listdir(job.extraction_path)) == ["first.mkv", "other.mkv"]
        self._process_job(job, par_error=True)

        assert job.nzo.status == Status.FAILED
        assert sorted(os.listdir(job.extraction_path)) == ["first.mkv", os.path.basename(other)]

    def test_crash_before_direct_unpack_has_ended_stops_it(self, job):
        volumes = write_set(job.made, "show", {"show.mkv": self.PAYLOAD})
        job.queue(volumes)
        for volume in volumes[:-1]:
            job.assemble(volume)
        with mock.patch.object(postproc, "globber", side_effect=OSError):
            self._process_job(job)

        assert job.nzo.status == Status.FAILED
        assert not job.unpacker.is_alive()
        assert not os.path.exists(job.extraction_path)

    def test_abort_after_it_ended_removes_the_output(self, job):
        """A job deleted while it waits for post-processing"""
        self._direct_unpack(job)
        assert os.listdir(job.extraction_path) == ["show.mkv"]
        job.unpacker.abort()
        assert not os.path.exists(job.extraction_path)
        assert job.nzo.unpack_dir_info is None
        assert not job.unpacker.has_work

    def test_abort_removes_the_folder_when_no_set_was_finished(self, job):
        os.makedirs(job.extraction_path, exist_ok=True)
        job.unpacker.abort()
        assert not os.path.exists(job.extraction_path)
        assert job.nzo.unpack_dir_info is None

    @pytest.mark.parametrize("overwrite, kept", [(True, ["show.mkv"]), (False, ["show(1).mkv", "show.mkv"])])
    def test_abort_after_it_ended_keeps_every_file_in_a_shared_folder(self, make_job, overwrite, kept):
        """Both jobs unpack a file with the same name to a shared folder"""
        job = make_job(flat_unpack=True)
        other = make_job(flat_unpack=True)
        directunpacker.cfg.overwrite_files.return_value = overwrite
        other.nzo.unpack_dir_info = job.nzo.unpack_dir_info
        self._direct_unpack(job)
        self._direct_unpack(other)

        job.unpacker.abort()
        assert sorted(os.listdir(job.extraction_path)) == kept
        assert not job.unpacker.has_work

    def test_deleted_job_that_went_back_for_more_par2_leaves_nothing(self, job, complete_dir):
        job.nzo.unpack_dir_info = None
        self._direct_unpack(job)
        self._process_job(job, re_add=True)
        assert os.listdir(complete_dir) == ["_UNPACK_job"]

        job.unpacker.abort()
        assert os.listdir(complete_dir) == []

    def test_abort_after_the_take_over_removes_nothing(self, job):
        self._direct_unpack(job)
        job.unpacker.take_over()
        job.unpacker.abort()
        assert os.listdir(job.extraction_path) == ["show.mkv"]

    def test_repair_starts_after_direct_unpack_has_ended(self, job):
        """Repair can rename the volumes it is reading"""
        volumes = write_set(job.made, "show", {"show.mkv": self.PAYLOAD})
        job.queue(volumes)
        for volume in volumes[:-1]:
            job.assemble(volume)
        assert job.unpacker.is_alive()
        assert self._process_job(job, par_error=True) == [False]

    def test_takes_a_finished_set_once(self, job):
        volumes = self._direct_unpack(job)
        assert self._rar_unpack(job, volumes) == ([os.path.join(job.extraction_path, "show.mkv")], False)
        assert self._rar_unpack(job, volumes) == (["extracted.mkv"], True)

    def test_removes_the_volumes_of_a_finished_set(self, job):
        job.nzo.delete = True
        self._rar_unpack(job, self._direct_unpack(job))
        assert os.listdir(job.incoming) == []

    def test_extracts_a_set_it_did_not_finish(self, job):
        self._direct_unpack(job)
        other = write_set(job.incoming, "other", {"other.mkv": self.PAYLOAD})
        assert self._rar_unpack(job, other) == (["extracted.mkv"], True)

    def test_takes_a_finished_set_listed_in_another_normalization(self, job):
        """HFS+ lists the volumes in NFD"""
        volumes = self._direct_unpack(job, "frènch_german_demö")
        nfd_volumes = [unicodedata.normalize("NFD", volume) for volume in volumes]
        assert nfd_volumes != volumes
        _newfiles, extracted = self._rar_unpack(job, nfd_volumes)
        assert not extracted

    def test_takes_a_finished_set_with_volumes_in_different_folders(self, job):
        """A later volume sorts before the first"""
        volumes = self._direct_unpack(job)
        volumes[0] = os.path.join(job.incoming, "z", os.path.basename(volumes[0]))
        _newfiles, extracted = self._rar_unpack(job, volumes)
        assert not extracted

    @pytest.mark.parametrize("par2_name", ["Foo.Bar/show.part%02d.rar", "Foo.Bar/foo.bar.part%02d.rar"])
    def test_takes_a_finished_set_the_quick_check_renamed(self, job, par2_name):
        self._direct_unpack(job)
        par2pack = {}
        for index, nzf in enumerate(job.nzo.finished_files, start=1):
            nzf.filepath = os.path.join(job.incoming, nzf.filename)
            nzf.crc32 = index
            name = par2_name % index
            par2pack[name] = FilePar2Info(name, b"", os.path.getsize(nzf.filepath), index)
        job.nzo.par2packs = {"par2set": par2pack}

        assert newsunpack.quick_check_set("par2set", job.nzo)

        volumes = [os.path.join(job.incoming, os.path.normpath(name)) for name in par2pack]
        assert all(os.path.exists(volume) for volume in volumes)
        _newfiles, extracted = self._rar_unpack(job, volumes)
        assert not extracted
