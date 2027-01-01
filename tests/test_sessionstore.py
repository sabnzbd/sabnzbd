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
tests.test_sessionstore - Testing the web-UI session store
"""

import sys
import threading
import time
from unittest import mock

import pytest

import sabnzbd.sessionstore as sessionstore


@pytest.fixture
def fp() -> str:
    """The fingerprint sessions created in this test's (default, blank) config match"""
    return sessionstore.credential_fingerprint()


def stored_sessions() -> dict:
    """The sessions in the file"""
    _version, sessions = sessionstore.load_admin(sessionstore.SESSIONS_FILE_NAME)
    return sessions


class TestSessionStore:
    def test_roundtrip_and_delete(self, session_store, fp):
        now = int(time.time())
        session_store.add("hash1", now, now + 2000, fp, "1.2.3.4", "agent")
        assert session_store.get("hash1") == {
            "created": now,
            "expires": now + 2000,
            "last_seen": now,
            "cred_fingerprint": fp,
            "ip": "1.2.3.4",
            "user_agent": "agent",
        }

        session_store.touch("hash1", now + 5000, now + 100, "5.6.7.8", "other")
        assert stored_sessions()["hash1"] == {
            "created": now,
            "expires": now + 5000,
            "last_seen": now + 100,
            "cred_fingerprint": fp,
            "ip": "5.6.7.8",
            "user_agent": "other",
        }

        session_store.delete("hash1")
        assert session_store.get("hash1") is None
        assert stored_sessions() == {}

    def test_mark_seen_updates_in_memory_only(self, session_store, fp):
        now = int(time.time())
        session_store.add("hash1", now, now + 2000, fp, "1.2.3.4", "agent")

        session_store.mark_seen("hash1", now + 100, "5.6.7.8", "other")
        session = session_store.get("hash1")
        assert session["last_seen"] == now + 100
        assert session["ip"] == "5.6.7.8"
        assert session["user_agent"] == "other"
        # Writing it at every request would be too much
        assert stored_sessions()["hash1"]["ip"] == "1.2.3.4"

    def test_mark_seen_unknown_token_is_a_noop(self, session_store):
        assert session_store.mark_seen("does-not-exist", int(time.time()), "1.2.3.4", "agent") is None

    def test_flush_persists_and_prunes(self, session_store, fp):
        now = int(time.time())
        session_store.add("live", now, now + 2000, fp, "1.2.3.4", "agent")
        session_store.add("dead", now, now + 2000, fp, "1.2.3.4", "agent")
        session_store.mark_seen("live", now + 100, "5.6.7.8", "other")
        session_store.get("dead")["expires"] = now - 10

        session_store.flush()

        (session,) = stored_sessions().values()
        assert (session["ip"], session["user_agent"], session["last_seen"]) == ("5.6.7.8", "other", now + 100)

    def test_flush_is_a_noop_when_never_loaded(self, session_store):
        # Never touched this instance, so it must not load the file purely to write it
        # straight back
        store = sessionstore.SessionStore()
        with mock.patch.object(store, "_save") as mock_save:
            store.flush()
        mock_save.assert_not_called()

    def test_user_agent_is_capped(self, session_store, fp):
        now = int(time.time())
        session_store.add("hash1", now, now + 2000, fp, "1.2.3.4", "u" * 5000)
        assert session_store.get("hash1")["user_agent"] == "u" * 200
        session_store.mark_seen("hash1", now, "1.2.3.4", "v" * 5000)
        assert session_store.get("hash1")["user_agent"] == "v" * 200

    def test_sessions_survive_a_restart(self, session_store, fp):
        now = int(time.time())
        session_store.add("hash1", now, now + 2000, fp, "1.2.3.4", "agent")
        assert sessionstore.SessionStore().get("hash1") is not None

    def test_expired_sessions_are_dropped(self, session_store, fp):
        """Also from the file, or the IP and user-agent would stay on disk"""
        now = int(time.time())
        # Adding purges before it inserts, so this one is still there to be dropped
        session_store.add("old", 0, now - 100, fp, "1.2.3.4", "agent")
        assert sessionstore.SessionStore().get("old") is None
        assert stored_sessions() == {}

        session_store.add("new", now, now + 2000, fp, "1.2.3.4", "agent")
        assert list(session_store.sessions) == ["new"]

    def test_generation_bump_drops_the_contents(self, session_store, monkeypatch, fp):
        now = int(time.time())
        session_store.add("hash1", now, now + 10000, fp, "1.2.3.4", "agent")
        monkeypatch.setattr(sessionstore, "SESSIONS_VERSION", sessionstore.SESSIONS_VERSION + 1)
        assert sessionstore.SessionStore().get("hash1") is None

    def test_unreadable_file_starts_empty(self, session_store, tmp_path):
        (tmp_path / sessionstore.SESSIONS_FILE_NAME).write_bytes(b"not a pickle" * 42)
        assert sessionstore.SessionStore().sessions == {}
        sessionstore.save_admin("not sessions", sessionstore.SESSIONS_FILE_NAME)
        assert sessionstore.SessionStore().sessions == {}

    def test_public_list_hides_the_hash_and_sorts_by_last_seen(self, session_store, fp):
        now = int(time.time())
        stale = "a" * 64
        recent = "b" * 64
        session_store.add(stale, now - 500, now + 2000, fp, "1.1.1.1", "old")
        session_store.add(recent, now - 100, now + 2000, fp, "2.2.2.2", "new")
        session_store.touch(recent, now + 2000, now, "2.2.2.2", "new")

        listed = session_store.public_list()
        assert [s["ip"] for s in listed] == ["2.2.2.2", "1.1.1.1"]
        assert all("hash" not in s and len(s["id"]) == sessionstore.SESSION_ID_LENGTH for s in listed)
        assert stale not in [s["id"] for s in listed]

    def test_public_list_drops_invalid_sessions(self, session_store, fp):
        """Expired, or from before a password change. Also from the file, like when loading."""
        now = int(time.time())
        session_store.add("live", now, now + 2000, fp, "1.1.1.1", "agent")
        session_store.add("expired", now, now + 2000, fp, "2.2.2.2", "agent")
        session_store.add("old-password", now, now + 2000, "stale-fingerprint", "3.3.3.3", "agent")
        session_store.get("expired")["expires"] = now - 10

        assert [s["ip"] for s in session_store.public_list()] == ["1.1.1.1"]
        assert list(session_store.sessions) == ["live"]
        assert list(stored_sessions()) == ["live"]

    def test_delete_by_id(self, session_store, fp):
        now = int(time.time())
        token_hash = "c" * 64
        session_store.add(token_hash, now, now + 2000, fp, "1.1.1.1", "agent")
        session_id = sessionstore.public_session_id(token_hash)

        assert session_store.delete_by_id("does-not-exist") is False
        assert session_store.delete_by_id(session_id) is True
        assert session_store.get(token_hash) is None
        assert stored_sessions() == {}

    def test_delete_all(self, session_store, fp):
        now = int(time.time())
        session_store.add("d" * 64, now, now + 2000, fp, "1.1.1.1", "agent")
        session_store.add("d" * 63 + "e", now, now + 2000, fp, "2.2.2.2", "agent")
        session_store.delete_all()
        assert session_store.public_list() == []
        assert sessionstore.SessionStore().public_list() == []

    def test_concurrent_changes(self, session_store, fp):
        """The post-processor saves the sessions while the web server adds them. Without a lock
        this lost sessions, or failed because the dictionary changed during the iteration."""
        now = int(time.time())
        errors = []

        def add_sessions(thread_id):
            for i in range(25):
                session_store.add(f"{thread_id}-{i}", now, now + 2000, fp, "1.1.1.1", "agent")

        def flush_sessions(_):
            for _ in range(50):
                session_store.flush()

        def run(target, thread_id):
            try:
                target(thread_id)
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=run, args=(add_sessions, i)) for i in range(8)]
        threads.append(threading.Thread(target=run, args=(flush_sessions, None)))
        # The threads have to interrupt each other, normally they are done too quickly for that
        switch_interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        finally:
            sys.setswitchinterval(switch_interval)

        assert errors == []
        assert len(session_store.sessions) == 200
