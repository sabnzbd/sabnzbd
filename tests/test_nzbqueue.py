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
tests.test_nzbqueue - Testing functions in nzbqueue.py
"""

import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import pytest

import sabnzbd
from sabnzbd.constants import (
    AddNzbFileResult,
    JOB_ADMIN,
    NZO_FILE,
    ONDISK_VERSION,
    ONDISK_FILE,
    RENAMES_FILE,
    Status,
    LOW_PRIORITY,
    NORMAL_PRIORITY,
    HIGH_PRIORITY,
    FORCE_PRIORITY,
    REPAIR_PRIORITY,
)
from sabnzbd.database import HistoryDB
from sabnzbd.downloader import Server
from sabnzbd.filesystem import save_compressed, save_data
from sabnzbd.nzb import NzbFile, NzbObject
from sabnzbd.nzbqueue import NzbQueue
from tests.testhelper import (
    FakeHistoryDB,
    SAB_DATA_DIR,
    SAB_NEWSSERVER_HOST,
    SAB_NEWSSERVER_PORT,
    create_and_read_nzb_fp,
    make_mock_nzo,
)


@pytest.fixture()
def nzbqueue_env(monkeypatch, mocker, tmp_path):
    sabnzbd.config.ConfigCat("*", {})

    sabnzbd.Scheduler = mocker.Mock()
    sabnzbd.Scheduler.analyse = mocker.Mock(return_value=False)
    sabnzbd.ArticleCache = mocker.Mock()
    sabnzbd.Assembler = mocker.Mock()
    sabnzbd.BPSMeter = mocker.Mock()
    sabnzbd.Downloader = SimpleNamespace(paused=False)
    sabnzbd.Downloader.servers = [
        Server(
            server_id="testserver1",
            displayname="testserver1",
            host=SAB_NEWSSERVER_HOST,
            port=SAB_NEWSSERVER_PORT,
            timeout=30,
            threads=8,
            priority=0,
            use_ssl=False,
            ssl_verify=3,
            ssl_ciphers="",
            pipelining_requests=1,
        )
    ]
    sabnzbd.NzbQueue = NzbQueue()
    sabnzbd.Downloader.disconnect = mocker.Mock()
    monkeypatch.setattr(sabnzbd.cfg.admin_dir, "get_path", lambda: str(tmp_path))
    monkeypatch.setattr(sabnzbd.cfg.download_dir, "get_path", lambda: str(tmp_path))

    yield

    del sabnzbd.NzbQueue
    del sabnzbd.Downloader
    del sabnzbd.BPSMeter
    del sabnzbd.Assembler
    del sabnzbd.ArticleCache
    del sabnzbd.Scheduler


def make_dummy_nzo(name: str, priority: int = NORMAL_PRIORITY, files: int = 2, articles: int = 3) -> NzbObject:
    work_name = f"job-{name}"

    article_size = 750_000
    nzo = NzbObject(work_name, priority=priority)
    nzo.files = [
        NzbFile(
            date=nzo.avg_date,
            subject=f"test-file-{file}",
            raw_article_db=[[f"{file}-article-{article}", article_size] for article in range(articles)],
            file_bytes=article_size * articles,
            nzo=nzo,
        )
        for file in range(files)
    ]

    return nzo


def add_jobs(queue: NzbQueue, *priorities: int) -> list[NzbObject]:
    """Queue job-a, job-b and so on, with these priorities"""
    jobs = [make_dummy_nzo(name, priority=priority) for name, priority in zip("abcde", priorities)]
    for nzo in jobs:
        queue.add(nzo, save=False, quiet=True)
    return jobs


def queue_order(queue: NzbQueue) -> list[str]:
    """Names of the queued jobs, without job-"""
    return [nzo.final_name.removeprefix("job-") for nzo in queue.queue_info()[3]]


def make_dummy_postproc_nzo(name: str, download_path: str, status: str = Status.QUEUED, pp_active: bool = False):
    """Mock NzbObject in the post-processing queue, with all the attributes
    add_active_history() needs so it can pass through build_history()"""
    return make_mock_nzo(
        nzo_id=f"SABnzbd_nzo_{name}",
        final_name=name,
        filename=f"{name}.nzb",
        status=status,
        pp_active=pp_active,
        repair=True,
        unpack=True,
        delete=True,
        bytes_downloaded=1024,
        correct_password="",
        download_path=download_path,
    )


@pytest.fixture()
def make_nzb_workdir(nzbqueue_env):
    def _make_workdir(
        name: str,
        on_disk: Optional[dict[str, list[bool]]] = None,
        renames: Optional[dict[str, str]] = None,
    ) -> str:
        """Create a working directory for nzbqueue from tests/data"""
        wdir = tempfile.TemporaryDirectory(prefix=name, dir=sabnzbd.cfg.download_dir.get_path()).name
        admin_dir = os.path.join(wdir, JOB_ADMIN)
        os.makedirs(admin_dir)

        # Copy test data, create NZB-file and __ADMIN__
        nzb_fp = create_and_read_nzb_fp(name)
        save_compressed(admin_dir, name, nzb_fp)
        shutil.copytree(os.path.join(SAB_DATA_DIR, name), wdir, dirs_exist_ok=True)
        if on_disk:
            save_data((ONDISK_VERSION, on_disk), ONDISK_FILE, admin_dir)
        if renames:
            save_data(renames, RENAMES_FILE, admin_dir)
        return wdir

    yield _make_workdir


@pytest.mark.usefixtures("nzbqueue_env")
class TestNzbQueue:
    def test_save_and_restore_(self):
        q = NzbQueue()
        joba = make_dummy_nzo("a")
        jobb = make_dummy_nzo("b")
        q.add(joba)
        q.add(jobb)

        # Mark one of joba articles as tried
        article = next(iter(joba.files[0].articles))
        article.add_to_try_list(sabnzbd.Downloader.servers[0])
        q.save()

        # Both should be in the queue
        assert q.get_nzo(joba.nzo_id)
        assert q.get_nzo(jobb.nzo_id)

        # Reload the queue with no repair
        q = NzbQueue()
        q.read_queue(0)
        joba = q.get_nzo(joba.nzo_id)
        jobb = q.get_nzo(jobb.nzo_id)
        assert joba
        assert jobb

        # Try list restored
        assert sabnzbd.Downloader.servers[0] in next(iter(joba.files[0].articles)).try_list

    def test_restore_downloads_articles_lost_from_the_cache_again(self):
        """Articles that were decoded but only held in memory when the process was killed"""
        q = NzbQueue()
        nzo = make_dummy_nzo("lost", files=2, articles=3)
        q.add(nzo)

        for nzf in nzo.files[:]:
            nzf.finish_import()
            written, lost, cached = nzf.decodetable
            for article in nzf.decodetable:
                article.decoded = True
                article.crc32 = 1
                nzo.remove_article(article, True)
            written.on_disk = True
            save_data(bytearray(b"data"), cached.get_art_id(), nzo.admin_path, do_pickle=False)
        assert not nzo.files
        q.save()

        q = NzbQueue()
        q.read_queue(0)
        restored = q.get_nzo(nzo.nzo_id)
        assert restored
        assert len(restored.files) == 2
        assert not restored.finished_files
        for rnzf in restored.files:
            written, lost, cached = rnzf.decodetable
            assert list(rnzf.articles) == [lost]
            assert not lost.decoded
            assert lost.crc32 is None
            assert written.on_disk
            assert cached.decoded
            assert not rnzf.deleted
            assert rnzf.bytes_left == lost.bytes
        assert restored.bytes_downloaded == 2 * (written.bytes + cached.bytes)

    @staticmethod
    def _queue_job(q: NzbQueue, name: str, files: int, articles: int) -> NzbObject:
        """Queued job that can write its files"""
        nzo = make_dummy_nzo(name, files=files, articles=articles)
        nzo.download_path = os.path.dirname(nzo.admin_path)
        nzo.files_table = {nzf.nzf_id: nzf for nzf in nzo.files}
        for index, nzf in enumerate(nzo.files):
            nzf.filename = f"file{index}.bin"
        q.add(nzo)
        return nzo

    @staticmethod
    def _restore(nzo: NzbObject) -> NzbObject:
        """The job as it was last saved, as after an unclean stop"""
        q = NzbQueue()
        q.read_queue(0)
        restored = q.get_nzo(nzo.nzo_id)
        assert restored and restored is not nzo
        return restored

    def test_restore_replaces_files_written_after_the_last_save(self):
        """The saved job does not know it wrote them, and they still have the names its files need"""
        q = NzbQueue()
        nzo = self._queue_job(q, "unsaved", files=2, articles=1)
        for nzf in nzo.files:
            Path(nzf.prepare_filepath()).write_bytes(b"partial")
            # Only the first one is saved with its path
            if nzf is nzo.files[0]:
                q.save()

        known, unknown = self._restore(nzo).files
        assert known.prepare_filepath() == nzo.files[0].filepath
        assert os.path.exists(known.filepath)
        assert not unknown.filepath
        assert unknown.prepare_filepath() == nzo.files[1].filepath
        assert not os.path.exists(unknown.filepath)

    def test_restore_replaces_the_leftover_of_a_finished_file(self):
        """A file of one article is finished before it has a path"""
        q = NzbQueue()
        nzo = self._queue_job(q, "finished", files=2, articles=1)
        q.save()
        filepath = Path(nzo.files[0].prepare_filepath())
        filepath.write_bytes(b"partial")

        restored = self._restore(nzo)
        nzf = restored.files[0]
        restored.remove_article(nzf.decodetable[0], True)
        assert nzf.deleted
        assert nzf.prepare_filepath() == str(filepath)
        assert not filepath.exists()

    @pytest.mark.parametrize("name", ["file0.bin", "FILE0.bin"])
    @pytest.mark.parametrize("has_path", [True, False])
    def test_restore_keeps_files_that_belong_to_another_file(self, has_path, name):
        q = NzbQueue()
        nzo = self._queue_job(q, "owned", files=2, articles=1)
        owner, other = nzo.files
        filepath = Path(owner.prepare_filepath())
        filepath.write_bytes(b"owned")
        other.filename = name
        if not has_path:
            # As a retry adds files that are not in the NZB
            owner.filepath = None
            nzo.remove_nzf(owner)
        q.save()

        restored = self._restore(nzo)
        assert restored.files[-1].prepare_filepath() != str(filepath)
        assert filepath.read_bytes() == b"owned"

    def test_restore_keeps_a_file_known_under_another_name(self):
        """A filesystem that ignores case can do this on any platform, a link stands in for it"""
        q = NzbQueue()
        nzo = self._queue_job(q, "alias", files=2, articles=1)
        owner, other = nzo.files
        filepath = Path(owner.prepare_filepath())
        filepath.write_bytes(b"owned")
        alias = filepath.with_name(other.filename)
        os.link(filepath, alias)
        q.save()

        restored = self._restore(nzo)
        assert restored.files[1].prepare_filepath() != str(alias)
        assert alias.read_bytes() == b"owned"

    def test_restore_uses_another_name_when_a_file_cannot_be_removed(self, monkeypatch):
        q = NzbQueue()
        nzo = self._queue_job(q, "locked", files=1, articles=1)
        q.save()
        filepath = Path(nzo.files[0].prepare_filepath())
        filepath.write_bytes(b"partial")

        def locked(path):
            raise PermissionError(path)

        restored = self._restore(nzo)
        monkeypatch.setattr("sabnzbd.nzb.object.remove_file", locked)
        assert restored.files[0].prepare_filepath() != str(filepath)
        assert filepath.read_bytes() == b"partial"

    def test_restore_keeps_the_admin_files(self):
        q = NzbQueue()
        nzo = self._queue_job(q, "admin", files=1, articles=1)
        q.save()

        restored = self._restore(nzo)
        saved_job = os.path.join(JOB_ADMIN, NZO_FILE)
        with pytest.raises(ValueError):
            restored.get_unique_filepath(saved_job)
        assert os.path.exists(os.path.join(restored.download_path, saved_job))

    def test_restore_requests_articles_that_were_in_flight(self):
        server = sabnzbd.Downloader.servers[0]
        q = NzbQueue()
        nzo = self._queue_job(q, "in-flight", files=1, articles=3)
        nzf = nzo.files[0]
        nzf.finish_import()
        # The second time there is nothing left to request, so the server is not asked again
        nzf.get_articles(server, [server], 10)
        nzf.get_articles(server, [server], 10)
        assert nzf.server_in_try_list(server)
        q.save()

        restored = self._restore(nzo)
        server.article_queue.clear()
        restored.get_articles(server, [server], 10)
        assert list(server.article_queue) == restored.files[0].decodetable

    def test_every_file_of_a_job_is_flushed_before_the_job_is_saved(self, mocker):
        q = NzbQueue()
        nzo = make_dummy_nzo("streamed", files=2, articles=1)
        q.add(nzo)
        nzo.files_table = {nzf.nzf_id: nzf for nzf in nzo.files}
        calls = []
        mocker.patch.object(NzbFile, "flush_writer", autospec=True, side_effect=lambda nzf: calls.append(nzf.nzf_id))
        mocker.patch("sabnzbd.nzb.object.save_data", side_effect=lambda data, *args, **kwargs: calls.append("save"))

        nzo.save_to_disk()

        assert calls[-1] == "save"
        assert {nzf.nzf_id for nzf in nzo.files} <= set(calls)

    def test_stop_idle_jobs_no_crash_on_exhausted_articles(self):
        """Ending an article removes it from nzf.articles, the dict that is being checked"""
        server = sabnzbd.Downloader.servers[0]

        nzo = make_dummy_nzo("stall-test", files=1, articles=3)
        nzf = nzo.files[0]

        # Load all articles into memory (only first is loaded at NzbFile init)
        nzf.finish_import()

        q = NzbQueue()
        # add() resets try lists, so saturate them after adding
        q.add(nzo)
        sabnzbd.NzbQueue = q

        # Saturate all try-lists so stop_idle_jobs enters the article-removal branch
        nzo.add_to_try_list(server)
        nzf.add_to_try_list(server)
        for article in list(nzf.articles):
            article.add_to_try_list(server)

        q.stop_idle_jobs()
        assert not nzf.articles
        assert nzo.nzo_info == {"missing_articles": 3}
        # No files are left, so the job ended
        sabnzbd.Assembler.process.assert_called_once_with(nzo)

    @pytest.mark.parametrize("removed_by", ["user", "retry", "unreadable"])
    def test_removed_files_leave_first_articles(self, removed_by, mocker, tmp_path):
        """The first article of a removed file is not requested, nor waited for"""
        server = sabnzbd.Downloader.servers[0]
        sabnzbd.Downloader.highest_server = lambda _: True
        nzo = NzbObject("job")
        for index in range(3):
            articles = [[f"{index}-{part}", 1000] for part in range(3)]
            nzo.add_nzf(NzbFile(nzo.avg_date, f'"file{index}.bin"', articles, 3000, nzo))
        queue = sabnzbd.NzbQueue
        queue.add(nzo, quiet=True)
        removed, *others = nzo.files
        verify_filenames = mocker.patch.object(nzo, "verify_all_filenames_and_resort")
        nzo.md5of16k = {b"hash": "name"}

        # The other first articles are done, so only the removed file is waited for
        for nzf in others:
            queue.register_article(nzf.decodetable[0])
        assert nzo.first_articles == [removed.decodetable[0]]
        verify_filenames.assert_not_called()

        if removed_by == "user":
            queue.remove_nzfs(nzo.nzo_id, [removed.nzf_id])
            assert nzo.bytes == 6000
        elif removed_by == "retry":
            (tmp_path / removed.filename).write_bytes(b"complete")
            nzo.check_existing_files(str(tmp_path))
        else:
            # In flight, so the job moves on to whole files
            removed.decodetable[0].fetcher = server
            os.remove(os.path.join(nzo.admin_path, removed.nzf_id))

        nzo.get_articles(server, sabnzbd.Downloader.servers, 20)

        assert removed.deleted
        assert not nzo.first_articles
        verify_filenames.assert_called_once()
        assert server.article_queue
        assert all(article.nzf in others for article in server.article_queue)

    @pytest.mark.parametrize("state", ["postponed", "postponed_twice", "downloading"])
    def test_deleted_par2_volume_is_not_added_back(self, state):
        """A par2 volume deleted by the user is not used for repair, a job waiting for it never ends"""
        nzo = NzbObject("job")
        nzo.repair = True
        for filename in ("data.bin", "set.vol0+1.par2", "set.vol1+2.par2"):
            articles = [[f"{filename}-{part}", 1000] for part in range(3)]
            nzo.add_nzf(NzbFile(nzo.avg_date, f'"{filename}"', articles, 3000, nzo))
        queue = sabnzbd.NzbQueue
        queue.add(nzo, quiet=True)
        deleted, kept = (nzf for nzf in nzo.files if nzf.filename != "data.bin")
        nzo.postpone_pars("set")
        if state != "postponed":
            assert nzo.add_parfile(deleted)
        if state == "postponed_twice":
            nzo.postpone_pars("set")
            assert nzo.extrapars["set"].count(deleted) == 2

        queue.remove_nzfs(nzo.nzo_id, [deleted.nzf_id])

        assert nzo.extrapars["set"] == [kept]
        assert not nzo.get_extra_blocks("set", deleted.blocks + kept.blocks)
        assert nzo.promote_par2(kept)
        assert deleted not in nzo.files

    def test_deleted_completed_par2_volume_is_still_used(self):
        """A par2 volume that is already on disk stays available for repair"""
        nzo = NzbObject("job")
        nzo.repair = True
        for filename in ("data.bin", "set.vol0+1.par2"):
            nzo.add_nzf(NzbFile(nzo.avg_date, f'"{filename}"', [[filename, 1000]], 1000, nzo))
        queue = sabnzbd.NzbQueue
        queue.add(nzo, quiet=True)
        volume = next(nzf for nzf in nzo.files if nzf.filename != "data.bin")
        nzo.postpone_pars("set")
        nzo.remove_article(volume.decodetable[0], True)
        assert volume.completed

        queue.remove_nzfs(nzo.nzo_id, [volume.nzf_id])

        assert nzo.extrapars["set"] == [volume]

    @pytest.mark.skipif(not sabnzbd.WINDOWS, reason="Legacy 3.0.0 queue fixture contains Windows-specific paths")
    def test_restore_legacy_queue_format_3_0_0(self, tmp_path, monkeypatch):
        fixture_path = Path(SAB_DATA_DIR) / "test_3_0_0_data_format"
        shutil.copytree(fixture_path, tmp_path, dirs_exist_ok=True)

        nzbqueue = NzbQueue()
        nzbqueue.read_queue(repair=0)

        assert nzbqueue.actives() == 1
        nzo = nzbqueue.get_nzo("SABnzbd_nzo_7ormqfeg")

        # Check a number of basis statistics and parameters
        assert nzo.nzo_id == "SABnzbd_nzo_7ormqfeg"
        assert nzo.work_name == "test_download_100MB"
        assert nzo.filename == "test_download_100MB.nzb"
        assert nzo.cat == "*"
        assert nzo.priority == 1
        assert nzo.pp == 3

        assert len(nzo.files_table) == 13
        assert len(nzo.files) == 4
        assert len(nzo.finished_files) == 1
        assert len(nzo.extrapars["par-files"]) == 8
        # The fixture holds none of the cached article data, so those articles are downloaded again
        assert len(nzo.saved_articles) == 0

        assert nzo.bytes == 114967316
        assert nzo.bytes_downloaded == 2261480
        assert nzo.bytes_missing == 0
        assert nzo.bytes_par2 == 42560
        assert nzo.bytes_tried == 13806024
        assert nzo.remaining == 101161292

        # Validate we can also load legacy NZF pickles from the restored NZO
        for nzf in nzo.files:
            nzf.finish_import()

        # Validate from specifc nzf some attributes
        cnzf = nzo.get_nzf_by_id("SABnzbd_nzf_799tdim0")
        assert cnzf.nzo == nzo
        assert cnzf.filename == "rar-files.part1.rar"
        assert cnzf.md5of16k == b"e\xc4^\x93\xc4\x92\xf9s\x057Oe!\x9dA\xe7"
        assert len(cnzf.articles) == 70
        assert len(cnzf.decodetable) == 73

        assert cnzf.bytes == 27049565
        assert cnzf.bytes_left == 24830645
        assert cnzf.crc32 is None

    def test_nzo_reuse(self, make_nzb_workdir):
        wdir = make_nzb_workdir("basic_rar5")

        nzo_id = sabnzbd.NzbQueue.repair_job(wdir, None, None)
        assert nzo_id
        nzo = sabnzbd.NzbQueue.get_nzo(nzo_id)
        # No files to download so goes straight to post-processing
        assert not nzo

    def test_nzo_reuse_failed_articles(self, make_nzb_workdir):
        wdir = make_nzb_workdir("basic_rar5", {"testfile.rar": [False]})

        nzo_id = sabnzbd.NzbQueue.repair_job(wdir, None, None)
        assert nzo_id
        nzo = sabnzbd.NzbQueue.get_nzo(nzo_id)
        assert nzo
        # testfile.rar is on disk, but it has missing articles
        assert nzo.files
        assert not nzo.finished_files

    def test_nzo_reuse_failed_articles_renamed(self, make_nzb_workdir):
        wdir = make_nzb_workdir(
            "basic_rar5",
            {"renamed.rar": [False]},
            {"renamed.rar": "testfile.rar"},
        )
        os.rename(os.path.join(wdir, "testfile.rar"), os.path.join(wdir, "renamed.rar"))

        nzo_id = sabnzbd.NzbQueue.repair_job(wdir, None, None)
        assert nzo_id
        nzo = sabnzbd.NzbQueue.get_nzo(nzo_id)
        assert nzo
        # renamed.rar is on disk, but it has missing articles
        assert nzo.files
        assert not nzo.finished_files

    def test_scan_jobs_known_jobs(self, mocker, monkeypatch, tmp_path):
        """Folders belonging to jobs in the download queue, the post-processing
        queue, or retryable from History must not be treated as orphans.
        Anything else in the incomplete folder is an orphan."""
        monkeypatch.setattr(HistoryDB, "db_path", str(tmp_path / "history1.db"))
        monkeypatch.setattr(HistoryDB, "startup_done", False)

        def make_job_folder(name: str) -> str:
            path = os.path.join(sabnzbd.cfg.download_dir.get_path(), name)
            os.makedirs(path, exist_ok=True)
            return path

        # Job in the download queue
        queued_nzo = make_dummy_nzo("queued", files=1, articles=1)
        sabnzbd.NzbQueue.add(queued_nzo, save=False)
        make_job_folder(queued_nzo.work_name)

        # Job waiting in the post-processing queue
        postproc_path = make_job_folder("job-postproc")
        pp_nzo = make_dummy_postproc_nzo("job-postproc", postproc_path)
        mocker.patch.object(sabnzbd, "PostProcessor", create=True)
        sabnzbd.PostProcessor.get_queue.return_value = [pp_nzo]

        with FakeHistoryDB(str(tmp_path / "history1.db")) as history_db:
            # The postproc job is also already in the history database, which briefly happens at the end of post-processing
            history_db.add_fake_history_job("job-postproc", Status.COMPLETED, path=postproc_path)
            # Failed job with the incomplete folder still on disk: retryable
            history_db.add_fake_history_job("job-failed", Status.FAILED, path=make_job_folder("job-failed"))
            # Failed job whose recorded incomplete folder no longer exists is not retryable, so a same-named folder is an orphan
            make_job_folder("job-gone")
            history_db.add_fake_history_job("job-gone", Status.FAILED, path=str(tmp_path / "elsewhere" / "job-gone"))
            # A failed URL-fetch (report = 'future') is always retryable, regardless of status or whether the folder exists
            history_db.add_fake_history_job(
                "job-future", Status.COMPLETED, path=make_job_folder("job-future"), futuretype=True
            )
            # Completed job: its folder should no longer exist, so treat leftovers as orphans
            history_db.add_fake_history_job("job-completed", Status.COMPLETED, path=make_job_folder("job-completed"))
            # Archived jobs are not visible to queue repair, even when they would
            # otherwise be retryable, so the folder is treated as an orphan
            history_db.add_fake_history_job(
                "job-archived", Status.FAILED, path=make_job_folder("job-archived"), archive=True
            )

        # Folder not known anywhere
        make_job_folder("job-orphan")

        orphans = sabnzbd.NzbQueue.scan_jobs(action=False)
        assert sorted(orphans) == ["job-archived", "job-completed", "job-gone", "job-orphan"]

        # With all_jobs=True the download queue itself is not considered registered
        orphans_all = sabnzbd.NzbQueue.scan_jobs(all_jobs=True, action=False)
        assert queued_nzo.work_name in orphans_all

    @pytest.fixture
    def queue(self, nzbqueue_env):
        return NzbQueue()

    def test_add_inserts_and_tracks_jobs(self, queue):
        jobs = add_jobs(queue, NORMAL_PRIORITY, LOW_PRIORITY, FORCE_PRIORITY)
        assert [queue.get_nzo(nzo.nzo_id) for nzo in jobs] == jobs
        assert queue.queue_info()[5] == 3
        assert queue_order(queue) == ["c", "a", "b"]

    def test_remove_removes_from_queue_and_table(self, queue):
        _, b, _ = add_jobs(queue, *[NORMAL_PRIORITY] * 3)
        assert queue.remove(b.nzo_id, cleanup=False, delete_all_data=False) is b
        assert queue.get_nzo(b.nzo_id) is None
        assert queue.queue_info()[5] == 2
        assert queue_order(queue) == ["a", "c"]

    def test_remove_multiple_and_remove_all(self, queue):
        ids = [nzo.nzo_id for nzo in add_jobs(queue, *[NORMAL_PRIORITY] * 5)]
        assert queue.remove_multiple(ids[1:3], delete_all_data=False) == ids[1:3]
        assert queue_order(queue) == ["a", "d", "e"]
        assert queue.remove_all(search="Job-D") == [ids[3]]
        assert queue_order(queue) == ["a", "e"]
        assert queue.remove_all() == [ids[0], ids[4]]
        assert queue.queue_info()[5] == 0

    def test_remove_multiple_writes_the_queue_admin_once(self, queue, monkeypatch, mocker):
        ids = [nzo.nzo_id for nzo in add_jobs(queue, *[NORMAL_PRIORITY] * 5)]

        save_admin = mocker.Mock()
        monkeypatch.setattr(sabnzbd.filesystem, "save_admin", save_admin)
        removed = queue.remove_multiple(ids, delete_all_data=False)

        assert set(removed) == set(ids)
        assert save_admin.call_count == 1

    def test_save_accepts_a_list_of_jobs(self, queue, monkeypatch, mocker):
        jobs = add_jobs(queue, *[NORMAL_PRIORITY] * 3)
        for nzo in jobs:
            mocker.patch.object(nzo, "save_to_disk")

        save_admin = mocker.Mock()
        monkeypatch.setattr(sabnzbd.filesystem, "save_admin", save_admin)
        queue.save(jobs[:2])

        # Only the listed jobs are written, the queue admin just once for the batch
        assert [nzo.save_to_disk.call_count for nzo in jobs] == [1, 1, 0]
        assert save_admin.call_count == 1

    def test_change_opts_sets_pp(self, queue):
        (a,) = add_jobs(queue, LOW_PRIORITY)
        assert queue.change_opts([a.nzo_id], pp=3) == 1
        assert a.pp == 3

    def test_change_script_only_when_valid(self, queue, monkeypatch):
        ids = [nzo.nzo_id for nzo in add_jobs(queue, NORMAL_PRIORITY, NORMAL_PRIORITY)]
        monkeypatch.setattr("sabnzbd.nzbqueue.is_valid_script", lambda script: script == "myscript.py")
        # An invalid script changes nothing
        for script, changed in (("myscript.py", 2), ("other.py", 0)):
            assert queue.change_script(ids, script=script) == changed
            assert [queue.get_nzo(nzo_id).script for nzo_id in ids] == ["myscript.py"] * 2

    def test_change_cat_updates_cat_pp_script_and_priority(self, queue, monkeypatch):
        monkeypatch.setattr(
            "sabnzbd.nzbqueue.cat_to_opts", lambda cat: (f"{cat}-cat", 2, "cat_script.py", FORCE_PRIORITY)
        )
        (a,) = add_jobs(queue, NORMAL_PRIORITY)
        assert queue.change_cat([a.nzo_id], cat="movies") == 1
        assert (a.cat, a.pp, a.script, a.priority) == ("movies-cat", 2, "cat_script.py", FORCE_PRIORITY)

    def test_change_name_updates_final_name(self, queue):
        (a,) = add_jobs(queue, NORMAL_PRIORITY)
        assert queue.change_name(a.nzo_id, "renamed") is True
        assert a.final_name == "renamed"

    def test_set_priority_moves_job_to_forced_top(self, queue):
        a, b, _ = add_jobs(queue, *[NORMAL_PRIORITY] * 3)
        # It already has this priority, so it stays where it is
        queue.set_priority([a.nzo_id], NORMAL_PRIORITY)
        assert queue_order(queue) == ["a", "b", "c"]

        b.status = Status.PAUSED
        queue.set_priority([b.nzo_id], FORCE_PRIORITY)
        assert queue_order(queue) == ["b", "a", "c"]
        assert b.priority == FORCE_PRIORITY
        assert b.status == Status.QUEUED

    def test_switch_takes_the_priority_of_the_new_position(self):
        """The interface sends the index of the other job, the API also allows its id"""
        low, normal, high = LOW_PRIORITY, NORMAL_PRIORITY, HIGH_PRIORITY
        for before, moved, target, order, after in (
            ((normal, normal, normal), 0, 2, "bca", (normal, normal, normal)),
            ((high, normal, normal), 0, 2, "bca", (normal, normal, normal)),
            ((high, high, normal), 0, 2, "bca", (high, normal, normal)),
            ((high, normal, normal), 2, 0, "cab", (high, high, normal)),
            # Below the first job of the next priority
            ((high, normal), 0, 1, "ba", (normal, normal)),
            ((high, normal, normal), 0, 1, "bac", (normal, normal, normal)),
            ((high, normal, low), 0, 1, "bac", (normal, normal, low)),
            # Within its own priority
            ((high, high, normal), 0, 1, "bac", (high, high, normal)),
        ):
            for by_index in (True, False):
                case = (before, moved, target, by_index)
                queue = NzbQueue()
                jobs = add_jobs(queue, *before)
                result = queue.switch(jobs[moved].nzo_id, str(target) if by_index else jobs[target].nzo_id)
                assert result == (target, after[target]), case
                assert queue_order(queue) == list(order), case
                assert tuple(nzo.priority for nzo in queue.queue_info()[3]) == after, case

    def test_send_back_keeps_job_removable_when_its_priority_changed(self, queue, monkeypatch):
        """The replacement job can resolve a different priority than the job it replaces"""
        _, old, _ = add_jobs(queue, HIGH_PRIORITY, HIGH_PRIORITY, NORMAL_PRIORITY)
        monkeypatch.setattr(old, "download_path", "/tmp/old", raising=False)
        monkeypatch.setattr("sabnzbd.nzbqueue.globber_full", lambda *a, **k: ["/tmp/old.nzb.gz"])

        def fake_process_single_nzb(*args, **kwargs):
            queue.remove(kwargs["nzo_id"], cleanup=False, delete_all_data=False)
            replacement = make_dummy_nzo("new", priority=NORMAL_PRIORITY)
            replacement.nzo_id = kwargs["nzo_id"]
            replacement.reuse = kwargs["reuse"]
            queue.add(replacement, save=False, quiet=True)
            return AddNzbFileResult.OK, [replacement.nzo_id]

        monkeypatch.setattr("sabnzbd.nzbqueue.process_single_nzb", fake_process_single_nzb)
        queue.send_back(old)

        assert queue_order(queue) == ["a", "new", "c"]
        # Otherwise it is not paused or aborted when it turns out to be encrypted
        assert queue.get_nzo(old.nzo_id).reuse is None
        assert queue.remove(old.nzo_id, cleanup=False, delete_all_data=False)
        assert queue_order(queue) == ["a", "c"]

    def test_send_back_replacement_rejected_to_history(self, queue, monkeypatch):
        """The parser can return OK for a job that went straight to history instead of the queue"""
        (old,) = add_jobs(queue, NORMAL_PRIORITY)
        monkeypatch.setattr(old, "download_path", "/tmp/old", raising=False)
        monkeypatch.setattr("sabnzbd.nzbqueue.globber_full", lambda *a, **k: ["/tmp/old.nzb.gz"])

        def fake_process_single_nzb(*args, **kwargs):
            queue.remove(kwargs["nzo_id"], cleanup=False, delete_all_data=False)
            return AddNzbFileResult.OK, [kwargs["nzo_id"]]

        monkeypatch.setattr("sabnzbd.nzbqueue.process_single_nzb", fake_process_single_nzb)
        queue.send_back(old)
        assert queue.queue_info()[3] == []

    def test_switch_accepts_any_index(self):
        for value2, order in (
            ("-1", "bca"),
            ("-2", "bac"),
            # Out of range, unparsable and non-decimal numerics all leave the queue alone
            ("99", "abc"),
            ("-99", "abc"),
            ("\u00b2", "abc"),
            ("abc", "abc"),
            ("", "abc"),
        ):
            queue = NzbQueue()
            queue.switch(add_jobs(queue, *[NORMAL_PRIORITY] * 3)[0].nzo_id, value2)
            assert queue_order(queue) == list(order), value2

        queue = NzbQueue()
        high, _ = add_jobs(queue, HIGH_PRIORITY, NORMAL_PRIORITY)
        assert queue.switch(high.nzo_id, "-1") == (1, NORMAL_PRIORITY)

    @pytest.mark.parametrize("via_set_priority", [False, True])
    @pytest.mark.parametrize(
        "priority", [REPAIR_PRIORITY, FORCE_PRIORITY, HIGH_PRIORITY, NORMAL_PRIORITY, LOW_PRIORITY]
    )
    def test_jobs_queue_in_arrival_order_within_their_priority(self, queue, priority, via_set_priority):
        """Every group keeps the order its jobs arrived in, so a repair re-add does not starve"""
        for name in "abc":
            nzo = make_dummy_nzo(name, priority=NORMAL_PRIORITY if via_set_priority else priority)
            queue.add(nzo, save=False, quiet=True)
            if via_set_priority:
                queue.set_priority([nzo.nzo_id], priority)

        assert queue_order(queue) == ["a", "b", "c"]

    def test_set_priority_keeps_the_order_of_the_selection(self, queue):
        """Changing the priority of several jobs at once must not reverse them"""
        queue.set_priority([nzo.nzo_id for nzo in add_jobs(queue, *[NORMAL_PRIORITY] * 3)], FORCE_PRIORITY)

        assert queue_order(queue) == ["a", "b", "c"]

    @pytest.mark.parametrize("add_order", [("forced", "repair"), ("repair", "forced")])
    def test_repair_outranks_forced(self, queue, add_order):
        """Whichever job arrives first, the repair job ends up above the forced one"""
        priorities = {"forced": FORCE_PRIORITY, "repair": REPAIR_PRIORITY}
        for name in add_order:
            queue.add(make_dummy_nzo(name, priority=priorities[name]), save=False, quiet=True)

        assert queue_order(queue) == ["repair", "forced"]

    def test_has_forced_jobs(self, queue):
        add_jobs(queue, NORMAL_PRIORITY, LOW_PRIORITY)
        assert queue.has_forced_jobs() is False
        forced = make_dummy_nzo("forced", priority=FORCE_PRIORITY)
        queue.add(forced, save=False, quiet=True)
        assert queue.has_forced_jobs() is True
        forced.status = Status.PAUSED
        assert queue.has_forced_jobs() is False

    def test_add_future_job_saves_with_expected_prefix(self, queue):
        """Queue repair deletes anything in the future folder not named SABnzbd_nzo_*"""
        nzo = NzbObject("future-job", futuretype=True)
        queue.add(nzo)

        written = os.listdir(nzo.admin_path)
        assert written
        assert all(name.startswith("SABnzbd_nzo_") for name in written), written

    @staticmethod
    def _add_jobs_to_sort(queue: NzbQueue):
        """Every field sorts a, B and c differently, d always stays on top"""
        for name, size, left, day, priority in (
            ("a", 300, 90, 2, NORMAL_PRIORITY),
            ("B", 100, 80, 3, NORMAL_PRIORITY),
            ("c", 200, 5, 1, NORMAL_PRIORITY),
            ("d", 250, 85, 2, HIGH_PRIORITY),
        ):
            nzo = make_dummy_nzo(name, priority=priority)
            nzo.bytes, nzo.bytes_tried, nzo.avg_date = size, size - left, datetime(2026, 1, day)
            queue.add(nzo, save=False, quiet=True)

    def test_sort_queue_every_field(self, queue):
        self._add_jobs_to_sort(queue)
        for field, order in (
            ("name", "aBc"),
            ("size", "Bca"),
            ("bytes", "Bca"),
            ("avg_age", "Bac"),
            ("remaining", "caB"),
            ("remaining_bytes", "cBa"),
        ):
            queue.sort_queue(field, "asc")
            assert queue_order(queue) == ["d", *order], field
            queue.sort_queue(field, "desc")
            assert queue_order(queue) == ["d", *reversed(order)], field

        # A job without a size is not done yet
        empty = make_dummy_nzo("empty")
        empty.bytes = empty.bytes_tried = 0
        queue.add(empty, save=False, quiet=True)
        queue.sort_queue("remaining", "asc")
        assert queue_order(queue) == ["d", "c", "a", "B", "empty"]

    @pytest.mark.parametrize(
        "auto_sort, order", [("name desc", "aBc"), ("remaining asc", "caB"), ("remaining_bytes asc", "cBa")]
    )
    def test_update_sort_order(self, queue, auto_sort, order):
        """Only what is left changes during the download"""
        self._add_jobs_to_sort(queue)
        sabnzbd.cfg.auto_sort.set(auto_sort)
        queue.update_sort_order()
        assert queue_order(queue) == ["d", *order]

    def test_auto_sort_when_a_job_is_added(self, queue):
        self._add_jobs_to_sort(queue)
        sabnzbd.cfg.auto_sort.set("name desc")
        queue.add(make_dummy_nzo("bb"), save=False)
        assert queue_order(queue) == ["d", "c", "bb", "B", "a"]
