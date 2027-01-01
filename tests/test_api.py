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
tests.test_api - Tests for API functions
"""

import builtins
import json
import os
import zlib
import pytest
from unittest import mock
from unittest.mock import Mock, patch
from starlette.requests import Request
from starlette.responses import Response
from starlette.datastructures import QueryParams, State

import sabnzbd.api as api
import sabnzbd.sessionstore
import sabnzbd
import sabnzbd.database as db
from sabnzbd.constants import DB_HISTORY_NAME, AddNzbFileResult, Status
from tests.testhelper import (
    FakeHistoryDB,
    make_mock_nzo,
    run_async,
    store_session,
)


def run_api_handler(kwargs) -> Response:
    """Run the (async) api_handler to completion, like the /api route does"""
    return run_async(api.api_handler(kwargs))


@pytest.fixture
def history_db(tmp_path, monkeypatch):
    """A real history database, also served by the pool"""
    monkeypatch.setattr(db.HistoryDB, "db_path", str(tmp_path / DB_HISTORY_NAME))
    monkeypatch.setattr(db.HistoryDB, "startup_done", False)
    pool = db.HistoryDBPool(max_connections=1)
    monkeypatch.setattr(sabnzbd, "db_pool", pool)
    with FakeHistoryDB(db.HistoryDB.db_path) as fake_history_db:
        yield fake_history_db
    pool.close()


class TestApiInternals:
    """Test internal functions of the API"""

    @pytest.mark.parametrize("params", [{}, {"mode": "invalid"}])
    def test_mode_invalid(self, params):
        assert "not implemented" in run_api_handler(QueryParams(params)).body.decode()

    def test_version(self):
        result = run_api_handler(QueryParams({"mode": "version"}))
        assert sabnzbd.__version__ in result.body.decode()

    def test_auth(self):
        result = run_api_handler(QueryParams({"mode": "auth"}))
        assert "apikey" in result.body.decode()

    @pytest.mark.parametrize(
        "label, expected",
        [
            (b"172.18.0.1", b"172.18.0.1"),
            (b"127.0.0.1", b"127.0.0.1"),
            (b"8.8.8.8", b"<REMOVED>"),
            (b"fe80::1", b"fe80::1"),
            (b"2001:4860::1", b"<REMOVED>"),
            # The port should not turn "8.8.8.8:12345" into the IPv6-looking "8:12345"
            (b"8.8.8.8:12345", b"<REMOVED>:12345"),
            (b"192.168.1.5:12345", b"192.168.1.5:12345"),
            # An IPv6 client is bracketed, and the brackets are part of the label
            (b"[2001:4860::1]:12345", b"<REMOVED>:12345"),
            (b"[fe80::1]:12345", b"[fe80::1]:12345"),
            # Every address in the forwarding chain
            (
                b"::ffff:172.18.0.1 (X-Forwarded-For: 8.8.8.8, 1.1.1.1)",
                b"::ffff:172.18.0.1 (X-Forwarded-For: <REMOVED>, <REMOVED>)",
            ),
            (
                b"2001:4860::1 (X-Forwarded-For: 192.168.0.50, 8.8.8.8)",
                b"<REMOVED> (X-Forwarded-For: 192.168.0.50, <REMOVED>)",
            ),
            (b"fe80::1 (X-Forwarded-For: fe80::2)", b"fe80::1 (X-Forwarded-For: fe80::2)"),
            # The peer a request arrived through
            (b"192.168.1.5:1 (via 10.0.0.1)", b"192.168.1.5:1 (via 10.0.0.1)"),
            (b"192.168.1.5:1 (via 8.8.8.8)", b"192.168.1.5:1 (via <REMOVED>)"),
            (
                b"192.168.1.5:1 (X-Forwarded-For: 8.8.8.8, 10.0.0.2) (via 10.0.0.1)",
                b"192.168.1.5:1 (X-Forwarded-For: <REMOVED>, 10.0.0.2) (via 10.0.0.1)",
            ),
        ],
    )
    def test_log_sanitize_remote_label(self, label, expected):
        line = b"2026-05-19 18:35:18,271::INFO::[notifier:169] Sending notification: login attempt from %s [Mozilla/5.0 (Windows NT 10.0; rv:150.0) Firefox/150.0] (type=warning, job_cat=None)\n"
        assert api.sanitize_line(line % label) == line % expected

    def test_log_sanitize_hostile_user_agent(self):
        assert api.sanitize_line(b"login attempt from 8.8.8.8:55170 []x]") == b"login attempt from <REMOVED>:55170 []x]"

    def test_log_response(self, tmp_path, monkeypatch):
        """The log and the ini are both complete and sanitized, and not sent line by line"""
        log_file = tmp_path / "sabnzbd.log"
        log_file.write_bytes(b"".join(b"Line %d\napikey = secret\n" % number for number in range(5000)))
        ini_file = tmp_path / "sabnzbd.ini"
        ini_file.write_bytes(b"[misc]\npassword = secret\nport = 8080")
        monkeypatch.setattr(sabnzbd, "LOGFILE", str(log_file))
        monkeypatch.setattr(api.config, "get_filename", lambda: str(ini_file))

        async def read_blocks():
            return [block async for block in api.build_log_response().body_iterator]

        header, *blocks = run_async(read_blocks())
        assert b"SABnzbd version" in header
        expected = b"".join(b"Line %d\napikey = <REMOVED>\n" % number for number in range(5000))
        assert b"".join(blocks) == expected + b"[misc]\npassword = <REMOVED>\nport = 8080"
        assert len(blocks) < 10

    def test_xml_output(self):
        data = {
            "text": "a<b",
            "empty": None,
            "files": [{"name": "one"}, {"name": "two"}],
            "other": [{"name": "three"}, "four", None, ["five"]],
            "pair": (1, 2),
        }
        result = api.report(QueryParams({"output": "xml"}), keyword="", data=data).body.decode()
        assert result.replace("\n", "") == (
            '<?xml version="1.0" encoding="UTF-8" ?><result><text>a&lt;b</text><empty></empty>'
            "<files><file><name>one</name></file><file><name>two</name></file></files>"
            "<other><slot><name>three</name></slot><item>four</item><item>None</item><list><item>five</item></list></other>"
            "<pair>1</pair><pair>2</pair></result>"
        )

    @pytest.mark.parametrize(
        "priority, expected",
        [
            ("1", {"position": 7}),
            ("high", {"status": False, "error": "expects integer value"}),
            ("", {"status": False, "error": "expects two parameters"}),
        ],
    )
    def test_queue_priority(self, priority, expected):
        params = {"mode": "queue", "name": "priority", "value": "one,two", "value2": priority}
        with mock.patch.object(sabnzbd, "NzbQueue", create=True) as nzbqueue_mock:
            nzbqueue_mock.set_priority.return_value = 7
            assert json.loads(run_api_handler(QueryParams(params)).body) == expected
        assert nzbqueue_mock.set_priority.mock_calls == ([mock.call(["one", "two"], 1)] if priority == "1" else [])

    def test_notifications(self):
        """Every service is tested with the settings in the request"""
        for service in ("prowl", "pushover", "pushbullet", "apprise", "nscript"):
            params = QueryParams({"mode": "test_" + service, "setting": "value"})
            with mock.patch.object(sabnzbd.notifier, "send_" + service, return_value="Failed " + service) as send:
                result = json.loads(run_api_handler(params).body)
            assert result == {"status": False, "error": "Failed " + service}
            send.assert_called_once_with("SABnzbd", "Test Notification", "other", force=True, test=params)

    def test_template_translation(self, monkeypatch):
        """Translations can be used in HTML and JS, and follow a change of the language"""
        monkeypatch.setattr(sabnzbd, "WEBUI_READY", False)
        try:
            for language in ("nl", "de"):
                monkeypatch.setattr(builtins, "T", lambda text: f"{language}\r\n\"{text}'")
                api.clear_trans_cache()
                assert api.Ttemplate("some text") == f"{language}&quot;some text&apos;"
        finally:
            monkeypatch.undo()
            api.Ttemplate.cache_clear()


class TestApiSessions:
    """The mode=sessions api-call: list and revoke web-UI login sessions"""

    def test_list(self, session_store):
        store_session(session_store, "one", created_offset=-10, ip="10.0.0.1")
        store_session(session_store, "two", ip="10.0.0.2")
        data = json.loads(run_api_handler(QueryParams({"mode": "sessions"})).body)
        assert [s["ip"] for s in data["sessions"]] == ["10.0.0.2", "10.0.0.1"]
        # Only a 16-char public id is exposed, never the stored token hash
        assert all(len(s["id"]) == 16 for s in data["sessions"])

    def test_delete_one(self, session_store):
        token_hash = store_session(session_store, "one")
        session_id = sabnzbd.sessionstore.public_session_id(token_hash)
        result = json.loads(
            run_api_handler(QueryParams({"mode": "sessions", "name": "delete", "value": session_id})).body
        )
        assert result["status"] is True
        assert session_store.get(token_hash) is None

    def test_delete_missing_value(self, session_store):
        result = json.loads(run_api_handler(QueryParams({"mode": "sessions", "name": "delete"})).body)
        assert result["status"] is False

    def test_delete_unknown_id(self, session_store):
        result = json.loads(run_api_handler(QueryParams({"mode": "sessions", "name": "delete", "value": "nope"})).body)
        assert result["status"] is False

    def test_delete_all(self, session_store):
        store_session(session_store, "one")
        store_session(session_store, "two")
        result = json.loads(run_api_handler(QueryParams({"mode": "sessions", "name": "delete_all"})).body)
        assert result["status"] is True
        assert session_store.public_list() == []


class TestApiScriptlog:
    """The mode=scriptlog api-call: the post-processing script output of a history job as plain text"""

    def test_returns_plain_text(self, history_db):
        nzo_id = history_db.add_fake_history_job("Ubuntu.Linux.ISO-Usenet")
        history_db.execute(
            "UPDATE history SET script_log = ? WHERE nzo_id = ?", (zlib.compress(b"<b>output</b>"), nzo_id)
        )
        history_db.connection.commit()
        result = run_api_handler(QueryParams({"mode": "scriptlog", "value": nzo_id}))
        assert result.media_type == "text/plain"
        assert result.body == b"<b>output</b>"

    def test_unknown_job_is_empty(self, history_db):
        assert run_api_handler(QueryParams({"mode": "scriptlog", "value": "SABnzbd_nzo_nope"})).body == b""

    def test_missing_value(self):
        result = json.loads(run_api_handler(QueryParams({"mode": "scriptlog"})).body)
        assert result["status"] is False


class TestOrphanPathTraversal:
    """Orphaned-job handlers must not allow deleting/adding paths outside the download folder"""

    @pytest.fixture
    def download_dir(self, tmp_path):
        """Point cfg.download_dir at a temporary folder for the duration of a test"""
        ddir = tmp_path / "incomplete"
        ddir.mkdir()
        with mock.patch.object(api.cfg.download_dir, "get_path", return_value=str(ddir)):
            yield str(ddir)

    # Values that must be silently rejected: absolute paths and '..' traversal escape the
    # download folder, an empty value resolves to the download folder itself
    traversal_values = [
        "/etc/passwd",  # absolute path overrides the join base
        "../../../etc/passwd",  # traversal with ..
        "..",  # the parent of the download folder
        "sub/../../escape",  # traversal hidden behind a valid component
        "",  # resolves to the download folder itself
    ]

    @pytest.mark.parametrize("value", traversal_values)
    def test_delete_orphan_does_not_remove_outside(self, download_dir, value):
        with mock.patch.object(api, "remove_all") as remove_all_mock:
            api._api_delete_orphan(value, {})
            remove_all_mock.assert_not_called()

    def test_delete_orphan_removes_valid_child(self, download_dir):
        with mock.patch.object(api, "remove_all") as remove_all_mock:
            api._api_delete_orphan("myjob", {})
            remove_all_mock.assert_called_once_with(os.path.join(download_dir, "myjob"), recursive=True)

    @pytest.mark.parametrize("value", traversal_values)
    def test_add_orphan_does_not_repair_outside(self, download_dir, value):
        with mock.patch.object(sabnzbd, "NzbQueue", create=True) as nzbqueue_mock:
            api._api_add_orphan(value, {})
            nzbqueue_mock.repair_job.assert_not_called()

    def test_add_orphan_repairs_valid_child(self, download_dir):
        with mock.patch.object(sabnzbd, "NzbQueue", create=True) as nzbqueue_mock:
            api._api_add_orphan("myjob", {})
            nzbqueue_mock.repair_job.assert_called_once_with(os.path.join(download_dir, "myjob"), None, None)


class TestRetryJobFuturetype:
    """A futuretype job never got past fetching its URL, so there is nothing on disk to
    repair: retry_job() has to re-fetch the URL instead of going through repair_job()"""

    @staticmethod
    def _add_futuretype_job(history_db) -> tuple[str, tuple]:
        """Add a failed URL-fetch to the history, return its nzo_id and stored settings"""
        nzo_id = history_db.add_fake_history_job(
            "Ubuntu.Linux.ISO-Usenet", status=Status.FAILED, category="catA", futuretype=True
        )
        stored_settings = history_db.get_other(nzo_id)
        assert stored_settings[0] == "future"
        return nzo_id, stored_settings

    def test_futuretype_job_url_is_refetched(self, history_db):
        nzo_id, (_, url, pp, script, cat) = self._add_futuretype_job(history_db)

        with (
            mock.patch.object(
                sabnzbd.urlgrabber, "add_url", return_value=(AddNzbFileResult.OK, ["new_nzo_id"])
            ) as add_url_mock,
            mock.patch.object(sabnzbd, "NzbQueue", create=True) as nzbqueue_mock,
        ):
            assert api.retry_job(nzo_id) == "new_nzo_id"

        # Retried with the settings stored in the history, but without the duplicate check:
        # the job that is being retried is still in the history at that point
        add_url_mock.assert_called_once_with(url, pp, script, cat, dup_check=False)
        # There is no incomplete folder to repair
        nzbqueue_mock.repair_job.assert_not_called()
        # The old entry is gone, the re-added job will create its own
        assert history_db.get_other(nzo_id) == ("", "", "", "", "")

    @pytest.mark.parametrize(
        "add_url_result",
        [
            (AddNzbFileResult.NO_FILES_FOUND, []),
            (AddNzbFileResult.ERROR, []),
            (AddNzbFileResult.RETRY, []),
            (AddNzbFileResult.PREQUEUE_REJECTED, []),
        ],
    )
    def test_futuretype_job_kept_in_history_when_refetch_fails(self, history_db, add_url_result):
        """Only a job that was actually re-added may leave the history, otherwise the
        failure disappears without anything taking its place"""
        nzo_id, stored_settings = self._add_futuretype_job(history_db)

        with mock.patch.object(sabnzbd.urlgrabber, "add_url", return_value=add_url_result):
            assert api.retry_job(nzo_id) is None

        assert history_db.get_other(nzo_id) == stored_settings


class TestHistory:
    @pytest.mark.parametrize("already_in_history", [False, True])
    def test_add_active_history(self, history_db, already_in_history):
        history_db.add_fake_history_job("completed_job")
        jobs, _total_items = history_db.fetch_history()
        (history_job,) = jobs

        nzo = make_mock_nzo(final_name="active_job", unpack_info={"unpack_info": ["placeholder unpack_info line"]})
        if already_in_history:
            nzo.nzo_id = history_job["nzo_id"]
        jobs = api.add_active_history([nzo], jobs)

        if already_in_history:
            assert jobs == [history_job]
        else:
            assert [job["name"] for job in jobs] == ["active_job", "completed_job"]
            # Both have to look the same to users of the API
            assert jobs[0].keys() == history_job.keys()

    def test_build_history_pages(self, history_db):
        """Jobs in post-processing come before the history, and count for the size of the page"""
        for number in range(3):
            history_db.add_fake_history_job(f"done_{number}", completed=1000 - number)
        active = [make_mock_nzo(nzo_id=f"id_{number}", final_name=f"active_{number}") for number in range(2)]

        with mock.patch.object(sabnzbd, "PostProcessor", create=True) as postprocessor_mock:
            postprocessor_mock.get_queue.return_value = active
            for start, limit, expected in (
                (0, 1, ["active_0"]),
                (0, 2, ["active_1", "active_0"]),
                (0, 4, ["active_1", "active_0", "done_0", "done_1"]),
                (2, 2, ["done_0", "done_1"]),
                (4, 2, ["done_2"]),
            ):
                items, active_size, total_size = api.build_history(start=start, limit=limit)
                assert [item["name"] for item in items] == expected, (start, limit)
                assert (active_size, total_size) == (2, 5), (start, limit)


@pytest.fixture
def renderable_header(monkeypatch):
    """Stand in for the runtime singletons build_header reads, so it can be called outside
    a running SABnzbd"""
    for name in ("Scheduler", "Downloader", "GUIHANDLER", "BPSMeter", "ArticleCache", "NzbQueue"):
        monkeypatch.setattr(sabnzbd, name, Mock(), raising=False)
    monkeypatch.setattr(sabnzbd.BPSMeter, "quota", 0.0, raising=False)
    monkeypatch.setattr(sabnzbd.BPSMeter, "left", 0.0, raising=False)
    monkeypatch.setattr(sabnzbd.Downloader, "bandwidth_perc", 0, raising=False)
    monkeypatch.setattr(sabnzbd.Downloader, "bandwidth_limit", 0, raising=False)
    disk = Mock(free=1.0, size=2.0)
    with patch("sabnzbd.api.diskspace_all", return_value=(disk, disk)):
        yield


class TestBuildHeaderCsrfToken:
    """build_header hands the page its CSRF token, but only when it has a request."""

    @pytest.mark.config({"username": "", "password": ""})
    def test_present_for_a_page_request(self, renderable_header):
        request = Mock(spec=Request)
        request.state.csrf_token = "a-token"
        assert api.build_header(request=request)["csrf_token"] == "a-token"

    @pytest.mark.config({"username": "", "password": ""})
    def test_absent_without_a_request(self, renderable_header):
        # The signature build_status() uses, and the one that reaches an API payload
        assert "csrf_token" not in api.build_header(trans_functions=False)
        assert "csrf_token" not in api.build_header()

    @pytest.mark.config({"username": "", "password": ""})
    def test_empty_when_no_middleware_published_one(self, renderable_header):
        """Routes that render without SecurityMiddleware having set it (/login) get an empty
        string rather than an AttributeError"""
        request = Mock(spec=Request)
        request.state = State({})
        assert api.build_header(request=request)["csrf_token"] == ""
