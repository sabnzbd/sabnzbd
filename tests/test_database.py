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
tests.test_database - Testing the history database and its connection pool
"""

import sqlite3
import threading
import time
from unittest import mock

import pytest

import sabnzbd
import sabnzbd.cfg
import sabnzbd.database as db
from sabnzbd.constants import Status
from tests.testhelper import FakeHistoryDB


@pytest.fixture
def pool(tmp_path, monkeypatch):
    """Fresh pool against a fresh database file"""
    monkeypatch.setattr(db.HistoryDB, "db_path", str(tmp_path / "history1.db"))
    monkeypatch.setattr(db.HistoryDB, "startup_done", False)
    pool = db.HistoryDBPool(max_connections=2, checkout_timeout=0.2)
    yield pool
    pool.close()


class TestHistoryDBPool:
    def test_last_returned_connection_is_reused(self, pool):
        with pool.connection() as first:
            with pool.connection() as second:
                assert first is not second
        with pool.connection() as reused:
            assert reused is first
            assert reused.execute("SELECT COUNT(*) FROM history")
        assert pool._created == 2

    def test_temporary_connection_when_exhausted(self, pool):
        with pool.connection() as first, pool.connection() as second:
            # Instead of waiting forever
            with pool.connection() as third:
                assert third not in (first, second)
            assert self._is_closed(third)
        assert pool._created == 2

    @staticmethod
    def _is_closed(history_db: db.HistoryDB) -> bool:
        try:
            history_db.connection.execute("SELECT 1")
        except sqlite3.ProgrammingError:
            return True
        return False

    def test_invalidate_discards_pooled_connections(self, pool):
        with pool.connection() as in_use:
            with pool.connection() as idle:
                pass
            pool.invalidate()
            assert self._is_closed(idle)
            assert not self._is_closed(in_use)
        assert self._is_closed(in_use)
        with pool.connection() as history_db:
            assert history_db.execute("SELECT COUNT(*) FROM history")
        assert pool._created == 1

    def test_other_database_path(self, pool, tmp_path, monkeypatch):
        with pool.connection() as first:
            pass
        monkeypatch.setattr(db.HistoryDB, "db_path", str(tmp_path / "other.db"))
        with pool.connection() as second:
            assert second is not first
        assert self._is_closed(first)

    def test_invalidate_spares_reconnected_instance(self, pool):
        with pool.connection() as first:
            pool.invalidate(reconnected=first)
        # The reconnected instance survives and is pooled again
        with pool.connection() as second:
            assert second is first

    def test_close(self, pool):
        with pool.connection() as in_use:
            with pool.connection() as idle:
                pass
            pool.close()
            assert self._is_closed(idle)
        assert self._is_closed(in_use)
        # Late checkout after shutdown still works, via a temporary connection
        with pool.connection() as late:
            assert late.execute("SELECT COUNT(*) FROM history")
        assert self._is_closed(late)

    def test_connection_usable_across_threads(self, pool):
        """Pooled connections move between (e.g. AnyIO worker) threads"""
        with pool.connection() as history_db:
            pass

        result = {}

        def worker():
            with pool.connection() as history_db2:
                result["same"] = history_db2 is history_db
                history_db2.execute("SELECT COUNT(*) FROM history")
                result["count"] = history_db2.cursor.fetchone()[0]

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()

        assert result["same"] is True
        assert result["count"] == 0

    def test_wal_mode_enabled(self, pool):
        with pool.connection() as history_db:
            history_db.execute("PRAGMA journal_mode;")
            assert history_db.cursor.fetchone()[0] == "wal"


class TestHistoryDBSnapshot:
    @staticmethod
    def _count_history_rows(db_file: str) -> int:
        connection = sqlite3.connect(db_file)
        try:
            return connection.execute("SELECT COUNT(*) FROM history").fetchone()[0]
        except sqlite3.Error:
            # Empty or inconsistent database
            return 0
        finally:
            connection.close()

    def test_snapshot_includes_uncheckpointed_wal_data(self, pool, tmp_path, monkeypatch):
        """The snapshot must contain transactions still in the WAL, which a
        raw copy of the main database file misses"""
        monkeypatch.setattr(sabnzbd, "db_pool", pool)
        with pool.connection() as history_db:
            assert history_db.execute(
                "INSERT INTO history (completed, name, nzb_name) VALUES (?, ?, ?)", (123, "job", "job.nzb")
            )

        # Snapshot sees the row
        snapshot = db.history_db_snapshot()
        assert snapshot
        snapshot_file = str(tmp_path / "snapshot.db")
        with open(snapshot_file, "wb") as snapshot_ref:
            snapshot_ref.write(snapshot)
        assert self._count_history_rows(snapshot_file) == 1

        # While the row is not in the main database file yet: it is in the WAL
        raw_file = str(tmp_path / "raw_copy.db")
        with open(db.HistoryDB.db_path, "rb") as source_ref, open(raw_file, "wb") as raw_ref:
            raw_ref.write(source_ref.read())
        assert self._count_history_rows(raw_file) == 0

    def test_snapshot_failure_returns_none(self, pool, monkeypatch):
        monkeypatch.setattr(sabnzbd, "db_pool", pool)
        with pool.connection() as history_db:
            pass
        # sqlite3.Connection attributes are read-only, so replace the HistoryDB
        # instance attribute with a mock whose backup() fails
        monkeypatch.setattr(history_db, "connection", mock.Mock(backup=mock.Mock(side_effect=sqlite3.Error)))
        assert db.history_db_snapshot() is None


class TestHistoryDB:
    def test_auto_history_purge(self, tmp_path):
        """Only completed jobs are purged, and the newest ones are kept"""
        now = time.time()
        with FakeHistoryDB(str(tmp_path / "history1.db")) as history_db:
            for option, kept, archived in (
                ("all", ["failed", "new", "old"], []),
                ("number-archive", ["failed", "new"], ["old"]),
                ("number-delete", ["failed", "new"], []),
                ("days-archive", ["failed", "new"], ["old"]),
                ("days-delete", ["failed", "new"], []),
                ("all-archive", ["failed"], ["new", "old"]),
                ("all-delete", ["failed"], []),
            ):
                history_db.execute("DELETE FROM history")
                history_db.add_fake_history_job("new", completed=now - 3600)
                history_db.add_fake_history_job("old", completed=now - 5 * 86400)
                history_db.add_fake_history_job("failed", completed=now - 9 * 86400, status=Status.FAILED)
                # Keeps 1 job or 1 day, depending on the option
                sabnzbd.cfg.history_retention_number.set(1)
                sabnzbd.cfg.history_retention_option.set(option)

                history_db.auto_history_purge()

                for archive, expected in ((False, kept), (True, archived)):
                    jobs, _total_items = history_db.fetch_history(archive=archive)
                    assert sorted(job["name"] for job in jobs) == expected, f"{option=} {archive=}"

    def test_failure_not_logged_as_added(self, pool, monkeypatch, caplog):
        monkeypatch.setattr(db, "build_history_info", mock.Mock(return_value=()))
        with pool.connection() as history_db:
            monkeypatch.setattr(history_db, "execute", mock.Mock(return_value=False))
            with caplog.at_level("INFO"):
                history_db.add_history_db(mock.Mock(final_name="job"), "", 0, "", "")
        assert "Added job" not in caplog.text
