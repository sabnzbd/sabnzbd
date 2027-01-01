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
tests.test_security - Testing authentication, sessions and the CSRF token
"""

import io
import time
from typing import Optional

import pytest
from unittest.mock import patch
from starlette.requests import Request
from starlette.responses import HTMLResponse
from starlette.datastructures import Headers, UploadFile
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

import sabnzbd
import sabnzbd.api as api
import sabnzbd.cfg as cfg
import sabnzbd.security as security
from sabnzbd.misc import is_local_addr, xff_trusted_networks
from sabnzbd import interface

from tests.testhelper import (
    api_request,
    config_save_middleware,
    mock_request,
    page_post,
    store_session,
    run_async,
)


def proxied_request(
    remote_ip: str,
    xff_header: Optional[str | list] = None,
    forwarded_header: Optional[str] = None,
    remote_port: int = 12345,
):
    """A request that really went through ProxyTrustMiddleware, so the headers, the resolved
    client and the trust verdict all agree with each other, exactly as in a served request.

    xff_header takes a list to send X-Forwarded-For as several header lines, which is what a
    proxy that appends rather than rewrites produces, and what a dict of headers cannot say."""
    captured = {}

    async def asgi_app(scope, receive, send):
        captured.update(scope)

    raw = []
    if xff_header is not None:
        for value in xff_header if isinstance(xff_header, list) else [xff_header]:
            raw.append((b"x-forwarded-for", value.encode("latin1")))
    if forwarded_header:
        raw.append((b"forwarded", forwarded_header.encode("latin1")))

    scope = {"type": "http", "client": (remote_ip, remote_port), "headers": raw}
    run_async(security.ProxyTrustMiddleware(asgi_app)(scope, None, None))

    request = mock_request(remote_ip=captured["client"][0], remote_port=captured["client"][1])
    request.headers = Headers(raw=raw)
    request.scope["headers"] = raw
    request.scope[security.SCOPE_PEER] = captured[security.SCOPE_PEER]
    request.scope[security.SCOPE_PEER_TRUSTED] = captured[security.SCOPE_PEER_TRUSTED]
    return request


def login_post(username: str = "", password: str = "", remote_ip: str = "127.0.0.1"):
    """A POST of the login form"""
    return mock_request(params={"username": username, "password": password}, method="POST", remote_ip=remote_ip)


def submit_login(username, password, remote_ip: str = "127.0.0.1"):
    """The response to the login form, with only the error as its page"""

    def render(file, search_list, status_code):
        return HTMLResponse(search_list["error"], status_code)

    with (
        patch.object(sabnzbd, "WEB_DIR_CONFIG", "", create=True),
        patch("sabnzbd.interface.build_header", return_value={}),
        patch("sabnzbd.interface.template_filtered_response", render),
    ):
        return run_async(interface.login_index(login_post(username, password, remote_ip)))


def file_part() -> UploadFile:
    """What a field sent as a multipart file parses into"""
    return UploadFile(file=io.BytesIO(b"user"), filename="part.txt")


def locked_out(request) -> bool:
    """Whether the cooldown is running for this client"""
    return security.login_cooldown_remaining(request) > 0


class TestHostileTokenValues:
    """Secrets arrive as text off the wire, and hmac.compare_digest refuses non-ASCII str"""

    # Headers and cookies are latin-1, so they carry any byte up to U+00FF. A form body is
    # UTF-8 and carries anything, including U+FFFD and a lone surrogate.
    WIRE_HOSTILE = ["\xff\xfe", "\xe9" * 64, "caf\xe9"]
    BODY_HOSTILE = [*WIRE_HOSTILE, "�", "\U0001f600", "\ud800"]

    def test_compare_helper_rejects_instead_of_raising(self):
        for value in self.BODY_HOSTILE:
            assert security.constant_time_equals(value, "a" * 64) is False
            assert security.constant_time_equals("a" * 64, value) is False
        # ...and still matches what it should
        assert security.constant_time_equals("a" * 64, "a" * 64) is True

    @pytest.mark.config({"username": "user", "password": "pass", "inet_exposure": 0})
    def test_hostile_session_cookie_is_rejected(self, session_store):
        """With the login enforced, a session cookie of hostile bytes matches no stored session"""
        for value in self.WIRE_HOSTILE:
            assert security.validate_any_session(mock_request(value)) is False

    @pytest.mark.config({"username": "", "password": "", "inet_exposure": 0})
    def test_hostile_csrf_token_in_header_is_rejected(self, session_store):
        for value in self.WIRE_HOSTILE:
            assert security.csrf_token_matches(mock_request(csrf=value)) is False
            assert config_save_middleware().denied_response(page_post(csrf=value)) is not None

    @pytest.mark.config({"username": "", "password": "", "inet_exposure": 0})
    def test_hostile_csrf_token_in_form_field_is_rejected(self, session_store):
        for value in self.BODY_HOSTILE:
            request = mock_request(params={security.CSRF_FIELD: value})
            assert security.csrf_token_matches(request) is False
            assert config_save_middleware().denied_response(page_post(csrf_field=value)) is not None

    def test_a_file_part_is_not_a_secret(self):
        """A field name sent as a multipart file gives an UploadFile, which has no .encode()"""
        assert security.constant_time_equals(file_part(), "a" * 64) is False
        # Compared against nothing rather than str()-ed, so no repr can stand in for a secret
        assert security.constant_time_equals(file_part(), str(file_part())) is False

    @pytest.mark.config({"username": "", "password": "", "inet_exposure": 0})
    def test_csrf_token_sent_as_a_file_part_is_refused(self, session_store):
        request = mock_request(params={security.CSRF_FIELD: file_part()})
        assert security.presented_csrf_token(request) == ""
        assert security.csrf_token_matches(request) is False
        denied = page_post(csrf_field=file_part())
        assert config_save_middleware().denied_response(denied) is not None

    @pytest.mark.config({"username": "", "password": "", "inet_exposure": 0})
    def test_apikey_sent_as_a_file_part_is_refused(self, session_store):
        request = mock_request(params={"mode": "queue", "name": "", "apikey": file_part()})
        response = interface.check_apikey(request)
        assert response is not None and response.status_code == 403


@pytest.mark.config({"username": "user", "password": "pass"})
class TestSessionAuth:
    def test_valid_session_authorizes(self, session_store):
        store_session(session_store, "good-token")
        assert security.validate_session(mock_request("good-token")) is True

    def test_no_cookie_rejected(self, session_store):
        assert security.validate_session(mock_request(None)) is False

    def test_expired_session_rejected_and_deleted(self, session_store):
        store_session(session_store, "old-token", expires_offset=-10)
        assert security.validate_session(mock_request("old-token")) is False
        # The stale row is cleaned up on rejection
        assert session_store.get(security.hash_session_token("old-token")) is None

    def test_credential_change_invalidates_session(self, session_store):
        store_session(session_store, "tok")
        assert security.validate_session(mock_request("tok")) is True
        # Changing the password changes the fingerprint, invalidating existing sessions
        cfg.password.set("newpass")
        assert security.validate_session(mock_request("tok")) is False

    def test_sliding_expiry_extends(self, session_store):
        # Store a session already past its refresh threshold so validation touches it
        store_session(session_store, "tok", expires_offset=security.SESSION_REFRESH_THRESHOLD)
        token_hash = security.hash_session_token("tok")
        before = session_store.get(token_hash)["expires"]
        assert security.validate_session(mock_request("tok")) is True
        after = session_store.get(token_hash)["expires"]
        assert after > before

    def test_recently_used_session_is_not_rewritten(self, session_store):
        store_session(session_store, "tok")
        token_hash = security.hash_session_token("tok")
        before = session_store.get(token_hash)["expires"]
        assert security.validate_session(mock_request("tok")) is True
        assert session_store.get(token_hash)["expires"] == before

    def test_last_seen_advances_even_without_a_persisted_touch(self, session_store, monkeypatch):
        """An unchanged client (same IP/agent, expiry not yet due a refresh) still gets a
        fresh last_seen, even though nothing is written to disk for it"""
        store_session(session_store, "tok")
        token_hash = security.hash_session_token("tok")
        before = session_store.get(token_hash)["last_seen"]

        real_time = time.time
        monkeypatch.setattr(time, "time", lambda: real_time() + 5)
        with patch.object(sabnzbd.SessionStore, "touch") as touch:
            assert security.validate_session(mock_request("tok")) is True
        touch.assert_not_called()
        assert session_store.get(token_hash)["last_seen"] > before

    def test_client_change_updates_in_memory_without_a_touch(self, session_store):
        """A moved client is reflected immediately (for public_list), but - like
        last_seen - does not by itself force a disk write; touch()/flush() do that"""
        # Fresh expiry, so nothing would be rewritten on the sliding-window rule alone
        store_session(session_store, "tok", ip="1.2.3.4", user_agent="old-agent")
        token_hash = security.hash_session_token("tok")
        request = mock_request("tok", headers={"User-Agent": "new-agent"})
        with patch.object(sabnzbd.SessionStore, "touch") as touch:
            assert security.validate_session(request) is True
        touch.assert_not_called()
        session = session_store.get(token_hash)
        assert session["ip"] == "127.0.0.1"
        assert session["user_agent"] == "new-agent"
        assert session["last_seen"] >= session["created"]

    def test_create_session(self, session_store):
        request = mock_request(remote_ip="10.20.30.40", headers={"User-Agent": "Mozilla/5.0 tester"})
        security.create_session(request, HTMLResponse(""))
        (session,) = session_store.sessions.values()
        assert session["ip"] == "10.20.30.40"
        assert session["user_agent"] == "Mozilla/5.0 tester"

    def test_session_cookie_attributes(self, session_store):
        always = {"httponly", "path=/", "samesite=strict"}
        for scheme, remember_me, expected in (
            ("http", False, always),
            ("https", False, {*always, "secure"}),
            ("http", True, {*always, "max-age=7776000"}),
        ):
            response = HTMLResponse("")
            security.create_session(mock_request(scheme=scheme), response, remember_me)
            _token, *attributes = response.headers["set-cookie"].lower().split("; ")
            assert set(attributes) == expected, f"{scheme=} {remember_me=}"


def test_login_needs_both_username_and_password():
    for username, password, expected in (
        ("", "", False),
        ("user", "", False),
        ("", "pass", False),
        ("user", "pass", True),
    ):
        cfg.username.set(username)
        cfg.password.set(password)
        assert security.login_configured() is expected, (username, password)


@pytest.mark.config({"username": "user", "password": "pass", "inet_exposure": 0})
class TestLogin:
    @pytest.fixture(autouse=True)
    def no_recorded_failures(self):
        security._login_attempts.clear()
        yield
        security._login_attempts.clear()

    @staticmethod
    def _fail(remote_ip: str = "127.0.0.1", times: int = security.LOGIN_MAX_ATTEMPTS):
        """A client that failed to log in, by default until it is locked out"""
        request = login_post(remote_ip=remote_ip)
        for _ in range(times):
            security.record_login_failure(request)
        return request

    @staticmethod
    def _serve_cooldown(seconds: int, remote_ip: str = "127.0.0.1"):
        """Rewind the cooldown rather than sleeping through it"""
        failures, cooldown_expiry = security._login_attempts[remote_ip]
        security._login_attempts[remote_ip] = (failures, cooldown_expiry - seconds)

    def test_correct_credentials(self, session_store):
        for username in ("user", "  user\t"):
            response = submit_login(username, "pass")
            assert response.status_code == 302, username
            assert "set-cookie" in response.headers, username
        assert len(session_store.sessions) == 2

    def test_wrong_credentials_are_refused(self, session_store):
        hostile = [*TestHostileTokenValues.BODY_HOSTILE, file_part()]
        for username, password in (
            ("user", "nope"),
            ("nope", "pass"),
            *((value, "pass") for value in hostile),
            *(("user", value) for value in hostile),
        ):
            security._login_attempts.clear()
            response = submit_login(username, password)
            assert response.status_code == 200, (username, password)
            assert b"Authentication failed" in response.body, (username, password)
        assert session_store.sessions == {}

    def test_lockout_after_too_many_failures(self, session_store):
        request = login_post()
        for _ in range(security.LOGIN_MAX_ATTEMPTS):
            assert locked_out(request) is False
            submit_login("user", "nope")
        assert locked_out(request) is True

        # Even the correct credentials are refused now
        response = submit_login("user", "pass")
        assert response.status_code == 429
        assert b"Too many" in response.body
        assert 0 < int(response.headers["Retry-After"]) <= security.LOGIN_LOCKOUT_TIME + 1
        assert session_store.sessions == {}

        # But only for this client
        assert submit_login("user", "pass", remote_ip="10.11.12.13").status_code == 302

    def test_success_restores_the_allowance(self, session_store):
        request = self._fail(times=security.LOGIN_MAX_ATTEMPTS - 1)
        submit_login("user", "pass")
        self._fail(times=security.LOGIN_MAX_ATTEMPTS - 1)
        assert locked_out(request) is False

    def test_cooldown_counts_down_and_expires(self):
        request = login_post()
        assert security.login_cooldown_remaining(request) == 0
        self._fail()
        # Rounded up, so it is never 0 while the client is still locked out
        remaining = security.login_cooldown_remaining(request)
        assert 0 < remaining <= security.LOGIN_LOCKOUT_TIME + 1

        self._serve_cooldown(security.LOGIN_LOCKOUT_TIME - 2)
        assert 0 < security.login_cooldown_remaining(request) < remaining
        self._serve_cooldown(3)
        assert locked_out(request) is False

    def test_cooldown_survives_a_wall_clock_jump(self, monkeypatch):
        request = self._fail()
        real_time = time.time
        monkeypatch.setattr(time, "time", lambda: real_time() + 3600 * 24 * 365)
        assert locked_out(request) is True

    def test_stale_entries_are_dropped(self):
        """Both by a failure and by a check of any other client, or the list would keep growing"""
        for other_client in (security.record_login_failure, locked_out):
            self._fail("10.11.12.13")
            self._serve_cooldown(security.LOGIN_LOCKOUT_TIME + 1, "10.11.12.13")
            other_client(login_post())
            assert "10.11.12.13" not in security._login_attempts


@pytest.mark.config({"username": "user", "password": "pass"})
class TestSessionAbsoluteDeadline:
    """SESSION_MAX_AGE, counted from the created stamp, caps a session however active it is"""

    def test_session_past_its_deadline_is_rejected_and_deleted(self, session_store):
        # Idle timeout still in the future, so only the absolute deadline can refuse this
        store_session(
            session_store,
            "old-tok",
            created_offset=-(security.SESSION_MAX_AGE + 60),
            expires_offset=security.SESSION_DURATION,
        )
        assert security.validate_session(mock_request("old-tok")) is False
        assert session_store.get(security.hash_session_token("old-tok")) is None

    def test_session_just_inside_its_deadline_still_works(self, session_store):
        store_session(
            session_store,
            "tok",
            created_offset=-(security.SESSION_MAX_AGE - 3600),
            expires_offset=security.SESSION_REFRESH_THRESHOLD,
        )
        assert security.validate_session(mock_request("tok")) is True

    def test_slide_is_clamped_to_the_deadline(self, session_store):
        # Deadline half a window away, and idle-expiry close enough that the slide fires
        created_offset = -(security.SESSION_MAX_AGE - security.SESSION_DURATION // 2)
        store_session(session_store, "tok", created_offset=created_offset, expires_offset=3600)
        token_hash = security.hash_session_token("tok")
        deadline = session_store.get(token_hash)["created"] + security.SESSION_MAX_AGE

        assert security.validate_session(mock_request("tok")) is True
        expires = session_store.get(token_hash)["expires"]
        assert expires == deadline
        # ...and it really was clamped, not just left alone
        assert expires < int(time.time()) + security.SESSION_DURATION

    def test_pinned_session_stops_being_rewritten(self, session_store):
        # created so that the deadline is an hour away, with expires already pinned to it
        store_session(
            session_store,
            "tok",
            created_offset=-(security.SESSION_MAX_AGE - 3600),
            expires_offset=3600,
        )
        token_hash = security.hash_session_token("tok")
        session = session_store.get(token_hash)
        assert session["expires"] == session["created"] + security.SESSION_MAX_AGE

        with patch.object(sabnzbd.SessionStore, "touch") as touch:
            assert security.validate_session(mock_request("tok")) is True
        touch.assert_not_called()
        assert session_store.get(token_hash)["expires"] == session["expires"]

    @pytest.mark.config({"username": "user", "password": "pass", "inet_exposure": 0})
    def test_check_apikey_accepts_session_without_key(self, session_store):
        store_session(session_store, "browser-token")
        # A local browser call with a valid session and its CSRF token, but no apikey
        assert interface.check_apikey(api_request("browser-token")) is None


class TestBypassedLoginSession:
    """With the login bypassed there is no session cookie: the request is trusted for being
    local, and its CSRF token binds to a stable identity rather than to a cookie."""

    @pytest.mark.config({"username": "", "password": ""})
    def test_any_session_holds_without_cookie(self):
        assert security.validate_any_session(mock_request(None)) is True

    @pytest.mark.config({"username": "user", "password": "pass", "inet_exposure": 0})
    def test_denied_without_cookie_when_login_enforced(self, session_store):
        assert security.validate_any_session(mock_request(None)) is False

    @pytest.mark.config({"username": "user", "password": "pass", "inet_exposure": 5})
    def test_waived_for_local_client_only(self, session_store):
        # inet_exposure 5 waives the login for local clients
        assert security.validate_any_session(mock_request(None)) is True
        # An external client still needs to log in
        assert security.validate_any_session(mock_request(None, remote_ip="9.8.7.6")) is False

    @pytest.mark.config({"username": "user", "password": "pass", "inet_exposure": 5})
    def test_check_apikey_accepts_waived_local_with_csrf(self, session_store):
        assert interface.check_apikey(api_request(None)) is None


class TestCsrfIdentity:
    """The CSRF token binds to a session identity; a request without one never matches"""

    @pytest.mark.config({"username": "", "password": ""})
    def test_bypassed_login_uses_the_stable_identity(self):
        assert security.csrf_identity(mock_request(None)) == security._ANONYMOUS_CSRF_IDENTITY

    @pytest.mark.config({"username": "user", "password": "pass", "inet_exposure": 0})
    def test_session_cookie_is_the_identity(self):
        # The cookie value stands as the identity whether or not it names a live session
        assert security.csrf_identity(mock_request("some-token")) == "some-token"

    @pytest.mark.config({"username": "user", "password": "pass", "inet_exposure": 0})
    def test_no_identity_when_login_enforced_without_cookie(self):
        assert security.csrf_identity(mock_request(None)) == ""

    @pytest.mark.config({"username": "user", "password": "pass", "inet_exposure": 0})
    def test_empty_identity_never_matches(self, session_store):
        """The token for the empty identity is computable only by this instance, yet a
        request that carries no identity must still be refused (guards direct callers)."""
        request = mock_request(csrf=security.csrf_token_for(""))
        assert security.csrf_identity(request) == ""
        assert security.csrf_token_matches(request) is False


class TestCheckAccess:
    @pytest.mark.parametrize(
        "remote_ip, local_ranges, xff_header, allowed",
        [
            ("10.11.12.13", None, None, True),
            ("10.11.12.13", None, "127.0.0.1", True),
            ("10.11.12.13", None, "127.1.2.3", True),
            ("10.11.12.13", None, "127.0.0.1:8080", True),  # Port stripped from XFF, leaving loopback
            ("10.11.12.13", None, "::1", True),
            ("10.11.12.13", None, "[::1]", True),
            ("10.11.12.13", None, "[::1]:8080", True),  # Port stripped from XFF, leaving loopback
            ("10.11.12.13", None, "localhost", False),  # Hostname in XFF
            ("10.11.12.13", None, "example.org", False),  # Hostname in XFF
            ("10.11.12.13", None, "192.168.1.1", True),
            ("10.11.12.13", None, "10.11.12.99", True),
            ("10.11.12.13", None, "8.7.6.5", False),  # XFF IP isn't local
            ("10.11.12.13", None, "192.168.1.1, 10.11.12.13", True),
            ("10.11.12.13", None, "192.168.1.1, 10.11.12.13, 9.8.7.6", False),  # Last XFF IP isn't local
            ("10.11.12.13", None, "192.168.1.1, 10.11.12.13, ::1", True),
            ("10.11.12.13", None, "192.168.1.1, 10.11.12.13, sabrules.example.org", False),  # Hostname in XFF
            ("10.11.12.13", "192.168.1.0/24", None, False),  # Remote IP not part of local ranges
            ("10.11.12.13", "192.168.1.0/24", "192.168.1.23", False),
            ("10.11.12.13", "192.168.1.0/24", "192.168.1.23, 10.11.12.1", False),
            ("10.11.12.13", "192.168.1.0/24, 10.0.0.0/8", "192.168.1.23", True),
            ("10.11.12.13", "192.168.2.0/24, 10.0.0.0/8", "192.168.1.23", False),
            ("10.11.12.13", "192.168.1.0/24, 10.0.0.0/24", "192.168.1.23", False),
            ("10.11.12.13", "10.11.12.0/24", "192.168.1.23", False),
            ("10.11.12.13", "2001:ffff::/64", None, False),
            ("10.11.12.13", "2001:ffff::/64, 192.168.1.0/24", None, False),
            ("13.12.11.10", None, None, False),  # Public, so the header is ignored
            ("13.12.11.10", None, "127.0.0.1", False),
            ("13.12.11.10", None, "192.168.1.1", False),
            ("13.12.11.10", "13.12.11.10", None, True),  # Local ranges include a public IP
            ("13.12.11.10", "13.12.11.10, 192.168.255.0/24", None, True),
            ("13.12.11.10", "13.12.11.10", "192.168.1.1", False),  # XFF not in local ranges
            ("13.12.11.10", "13.12.11.10, 192.168.255.0/24", "192.168.1.1", False),
            ("13.12.11.10", "13.0.0.0/12", None, True),
            ("13.12.11.10", "13.0.0.0/12, 192.168.255.0/24", None, True),
            ("13.12.11.10", "13.0.0.0/12", "192.168.1.1", False),  # XFF not in local ranges
            ("13.12.11.10", "13.0.0.0/12, 192.168.255.0/24", "192.168.1.1", False),
            ("127.6.6.6", None, None, True),
            ("127.6.6.6", None, "127.0.0.1", True),
            ("127.6.6.6", None, "8.7.6.5", False),  # XFF IP isn't local
            ("127.6.6.6", "192.168.1.0/24", None, True),  # Remote IP is loopback, local ranges be damned
            ("127.6.6.6", "192.168.1.0/24", "192.168.1.23", True),
            ("127.6.6.6", "192.168.1.0/24", "192.168.1.23, 127.0.0.1", True),
            ("127.6.6.6", "192.168.1.0/24, 127.0.0.0/8", "192.168.1.23", True),
            ("127.6.6.6", "192.168.2.0/24, 127.0.0.0/8", "192.168.1.23", False),  # Access denied by XFF
            ("127.6.6.6", "192.168.2.0/24, 127.0.0.0/8", "5.6.7.8", False),  # Idem
            ("127.6.6.6", "192.168.1.0/24, 127.0.0.0/8", "192.168.1.23, 5.6.7.8", False),  # Idem
            ("127.6.6.6", "192.168.1.0/24, 10.0.0.0/24", "::1", True),
            ("127.6.6.6", "127.6.6.0/24", "192.168.1.23", False),  # Access denied by XFF
            ("127.6.6.6", "2001:ffff::/32", None, True),
            ("127.6.6.6", "2001:ffff::/32, 192.168.1.0/24", None, True),
            ("127.6.6.6", "2001:ffff::/32", "2001:ffff:a:b:c:d:e:f", True),
            ("127.6.6.6", "2001:ffff::/32, 192.168.1.0/24", "2001:ffff:a:b:c:d:e:f, 192.168.1.1", True),
            ("127.6.6.6", "2001:ffff::/32", "666:ffff:a:b:c:d:e:f", False),  # Access denied by XFF
            ("127.6.6.6", "2001:ffff::/32, 192.168.1.0/24", "666:ffff:a:b:c:d:e:f, 192.168.1.1", False),  # Idem
            ("DEAD:BEEF:2023:007::1", None, None, False),
            ("DEAD:BEEF:2023:007::1", None, "127.0.0.1", False),
            ("DEAD:BEEF:2023:007::1", None, "192.168.1.1", False),
            ("DEAD:BEEF:2023:007::1", "dead:beef::/32", None, True),  # Local ranges include a public IPv6
            # Local, but not a local network, so not trusted to send a header
            ("DEAD:BEEF:2023:007::1", "dead:beef::/32", "127.0.0.1", False),
            ("DEAD:BEEF:2023:007::1", "dead:beef::/32", "192.168.1.1", False),
            # IPv4 addresses on a dual-stack listener
            ("::ffff:192.168.0.10", None, None, True),
            ("::ffff:192.168.0.10", "132.10.", None, False),
            ("::ffff:132.10.0.10", "132.10.", None, True),
        ],
    )
    @pytest.mark.config(lambda params: {"local_ranges": params["local_ranges"]})
    def test_check_access(self, remote_ip, local_ranges, xff_header, allowed):
        # Not as parameters, because thousands of separate tests are slow
        for verify_xff_header in (False, True):
            cfg.verify_xff_header.set(verify_xff_header)
            request = proxied_request(remote_ip, xff_header=xff_header)
            # An unverified header leaves us with no client to grant access to
            is_local = allowed and (verify_xff_header or not xff_header)
            for inet_exposure in range(6):
                cfg.inet_exposure.set(inet_exposure)
                for access_type in range(1, 7):
                    assert security.check_access(request, access_type) is (
                        access_type <= inet_exposure or is_local
                    ), f"{access_type=} {inet_exposure=} {verify_xff_header=}"

    @pytest.mark.parametrize(
        "local_ranges, xff_ips, expected_result",
        [
            ([], "4.3.2.1", "4.3.2.1"),
            ([], "4.3.2.1:56789", "4.3.2.1"),
            ([], "42:1b5::beef", "42:1b5::beef"),
            # Only local addresses, so the first one
            ([], "10.10.10.10, 192.168.0.1, ::1", "10.10.10.10"),
            # Otherwise the last one that is not a trusted proxy
            ([], "127.0.0.1, 4.3.2.1, 666::1, 10.10.10.10, 127.0.0.1", "666::1"),
            # A public local range is not a trusted proxy
            (["192.168.0.0/16", "4.3.2.0/24"], "10.10.10.10, 4.3.2.1", "4.3.2.1"),
            (["192.168.0.0/16", "4.3.2.0/24"], "4.3.2.1, 192.168.0.1", "4.3.2.1"),
            # Neither is a private address outside the local ranges, but loopback always is
            (["192.168.0.0/16", "4.3.2.0/24"], "4.3.2.1, 10.10.10.10", "10.10.10.10"),
            (["8.8.8.8"], "4.3.2.1, 192.168.0.1, 10.10.10.10, 127.0.0.1", "10.10.10.10"),
            (["666::/48"], "4.3.2.1, 192.168.0.1, 10.10.10.10, ::1", "10.10.10.10"),
        ],
    )
    @pytest.mark.config(lambda params: {"local_ranges": params["local_ranges"]})
    def test_effective_client_from_xff(self, local_ranges, xff_ips, expected_result):
        assert proxied_request("127.0.0.1", xff_ips).client.host == expected_result

    @pytest.mark.config({"api_warnings": True})
    def test_check_access_without_client(self):
        """request.client can be None on unix sockets, which should not raise while logging either"""
        request = mock_request()
        request.client = None
        for inet_exposure in (0, 2, 4):
            cfg.inet_exposure.set(inet_exposure)
            for access_type in range(1, 7):
                allowed = security.check_access(request, access_type, warn_user=True)
                assert allowed is (access_type <= inet_exposure), f"{access_type=} {inet_exposure=}"
        interface.log_warning_and_ip(request, "txt")

    @pytest.mark.parametrize(
        "local_ranges, expected_networks, unexpected_networks",
        [
            # Without local_ranges: loopback plus all private address space
            (None, ["127.0.0.0/8", "::1/128", "10.0.0.0/8", "192.168.0.0/16", "::ffff:10.0.0.0/104"], []),
            # With local_ranges: loopback plus the configured ranges only
            (
                "192.168.1.0/24",
                ["127.0.0.0/8", "::1/128", "192.168.1.0/24", "::ffff:192.168.1.0/120"],
                ["10.0.0.0/8", "172.16.0.0/12"],
            ),
        ],
    )
    @pytest.mark.config(lambda params: {"local_ranges": params["local_ranges"]})
    def test_xff_trusted_networks(self, local_ranges, expected_networks, unexpected_networks):
        networks = xff_trusted_networks()
        for network in expected_networks:
            assert network in networks
        for network in unexpected_networks:
            assert network not in networks


class TestForwardedHeaderTrust:
    """A forwarded header means the peer is speaking for someone else. Unless the client was
    resolved from it, the peer's own address must not stand in for theirs."""

    @pytest.mark.parametrize(
        "verify_xff_header, xff_header, forwarded_header, expected",
        [
            # Nothing forwarded: the peer is the client, exactly as before
            (True, None, None, True),
            (False, None, None, True),
            # A trusted local peer speaking for a local client stays local
            (True, "192.168.1.50", None, True),
            # ...but not when we were told never to trust the header
            (False, "192.168.1.50", None, False),
            # A trusted local peer speaking for the internet resolves to the internet
            (True, "8.8.8.8", None, False),
            (False, "8.8.8.8", None, False),
            # RFC 7239 is not parsed, so it can only tell us the client is someone else
            (True, None, 'for="8.8.8.8"', False),
            (False, None, 'for="8.8.8.8"', False),
            # X-Forwarded-For wins when both are present
            (True, "192.168.1.50", 'for="8.8.8.8"', True),
            # An empty header tells us nothing, so the peer is still the client
            (True, "", None, True),
        ],
    )
    @pytest.mark.config(lambda params: {"verify_xff_header": params["verify_xff_header"], "inet_exposure": 0})
    def test_unresolved_client_is_not_local(self, verify_xff_header, xff_header, forwarded_header, expected):
        request = proxied_request("192.168.1.5", xff_header=xff_header, forwarded_header=forwarded_header)
        assert security.check_access(request, access_type=4) is expected

    @pytest.mark.config({"verify_xff_header": False, "inet_exposure": 5, "username": "u", "password": "p"})
    def test_login_is_not_bypassed_behind_an_unverified_proxy(self):
        """The escalation this exists to remove: at inet_exposure 5 a client considered local
        is let through without a login, so a proxy standing in for the client handed that
        bypass to everyone behind it."""

        assert security.login_bypassed(proxied_request("127.0.0.1", xff_header="8.8.8.8")) is False
        # A genuinely local client with no proxy in front is unaffected
        assert security.login_bypassed(proxied_request("127.0.0.1")) is True

    @pytest.mark.config({"xff_trusted_hosts": ["104.16.0.0/13"]})
    def test_trusted_hosts_grant_no_local_access(self):
        """The point of splitting this off from local_ranges: a public reverse proxy can be
        trusted to speak for others without any of its addresses counting as local."""

        assert "104.16.0.0/13" in xff_trusted_networks()
        assert is_local_addr("104.16.0.1") is False
        # The proxy speaks, and the real client is who we act on
        request = proxied_request("104.16.0.1", xff_header="8.8.8.8")
        assert security.client_address(request).host == "8.8.8.8"

    @pytest.mark.config({"xff_trusted_hosts": ["104.16.0.0/13"]})
    def test_trusted_hosts_replace_the_default(self):
        """An explicit list is the whole trust boundary, so trust can be narrowed below the
        LAN default rather than only widened."""

        assert "10.0.0.0/8" not in xff_trusted_networks()
        # A LAN peer outside the list cannot speak for anyone
        request = proxied_request("10.11.12.13", xff_header="10.11.12.99")
        assert security.check_access(request, access_type=4) is False

    @pytest.mark.config({"local_ranges": ["192.168.1."]})
    def test_legacy_local_range_is_a_trusted_proxy(self):
        """Old-style local_ranges entries used to reach uvicorn verbatim, where they became
        literals that never matched, leaving such a peer local but untrusted: its header was
        ignored and it stood in for its own clients."""

        assert "192.168.1.0/24" in xff_trusted_networks()
        assert is_local_addr("192.168.1.5") is True
        request = proxied_request("192.168.1.5", xff_header="8.8.8.8")
        assert security.client_address(request).host == "8.8.8.8"

    @pytest.mark.config({"xff_trusted_hosts": ["*"]})
    def test_wildcard_is_not_a_trust_list(self):
        """`*` would hand the choice of client address to anyone who can reach us, so it is
        not accepted. It is refused like any other entry that is not a network, which leaves
        loopback trusted rather than everybody."""

        assert xff_trusted_networks() == ["127.0.0.0/8", "::ffff:127.0.0.0/104", "::1/128"]
        # The peer speaks only for itself, so a header from it is not resolved
        request = proxied_request("8.8.8.8", xff_header="1.1.1.1")
        assert security.client_address(request).host == "8.8.8.8"
        assert security.check_access(request, access_type=4) is False

    @pytest.mark.config({"xff_trusted_hosts": ["192.168.1.0/24", "not-a-network", "10."]})
    def test_invalid_entries_are_skipped_not_fatal(self):
        """One bad entry must not take the valid ones down with it, because that would fall
        back to trusting the whole local network."""

        networks = xff_trusted_networks()
        assert "192.168.1.0/24" in networks
        assert "10.0.0.0/8" in networks
        assert "not-a-network" not in networks

    @pytest.mark.config({"local_ranges": ["192.168.1.0/24"], "inet_exposure": 0})
    def test_local_ranges_can_only_narrow_trust(self):
        """Saying who counts as local restricts who may speak for others, and never widens it.
        A LAN neighbour outside local_ranges has no access of its own, so it must not be able
        to claim an address that does."""

        assert "10.0.0.0/8" not in xff_trusted_networks()
        outsider = proxied_request("10.11.12.13")
        assert security.check_access(outsider, access_type=4) is False
        # The same neighbour claiming an address inside local_ranges gets no further
        forged = proxied_request("10.11.12.13", xff_header="192.168.1.23")
        assert security.check_access(forged, access_type=4) is False

    @pytest.mark.config({"local_ranges": ["8.8.8.0/24"], "inet_exposure": 0})
    def test_public_local_range_speaks_only_for_itself(self):
        """local_ranges accepts any range, including a public one. Being called local says
        nothing about being trusted to name other clients."""

        assert "8.8.8.0/24" not in xff_trusted_networks()
        # It keeps the local access it was given
        assert security.check_access(proxied_request("8.8.8.8"), access_type=4) is True
        # ...but cannot hand it to anyone else
        forged = proxied_request("8.8.8.8", xff_header="1.2.3.4")
        assert security.check_access(forged, access_type=4) is False

    @pytest.mark.parametrize("remote_ip", ["2002::1", "2001::1", "203.0.113.5", "240.0.0.1"])
    @pytest.mark.config({"inet_exposure": 0})
    def test_routable_special_ranges_are_not_local(self, remote_ip):
        """These are private only in the sense that ipaddress.is_private means "not ordinary
        public internet". 6to4 and Teredo in particular are globally routable, so counting
        them as a local network handed such clients local access, and at inet_exposure 5
        entry without a password."""

        assert security.check_access(mock_request(remote_ip=remote_ip), access_type=4) is False

    @pytest.mark.parametrize(
        "xff_header",
        [
            # A proxy that appends rather than rewrites sends a second line, so a client can
            # prepend one of its own. Reading only the first line would miss the real chain.
            ["", "8.8.8.8"],
            ["", "", "8.8.8.8"],
            ["8.8.8.8", ""],
            # Nothing the resolver can take an address from, so the peer is still not the client
            [",,,"],
            [" "],
            ["", ","],
        ],
    )
    @pytest.mark.config({"verify_xff_header": False, "inet_exposure": 0})
    def test_header_split_over_lines_is_still_a_header(self, xff_header):
        """The guard has to see the header the way the resolver does. Starlette returns the
        first line and ProxyHeadersMiddleware joins them all, so asking for one line let a
        prepended empty value hide a chain and leave the proxy standing in for its client."""

        request = proxied_request("127.0.0.1", xff_header=xff_header)
        assert security.check_access(request, access_type=4) is False

    @pytest.mark.config({"verify_xff_header": True, "inet_exposure": 0})
    def test_trusted_peer_sending_an_unusable_header(self):
        """A trusted proxy whose header names nobody leaves request.client as the proxy. It
        was speaking for someone, so its own address must not be taken for theirs."""

        assert security.check_access(proxied_request("192.168.1.5", xff_header=",,,"), access_type=4) is False
        # ...while a header naming a local client still resolves as it should
        resolved = proxied_request("192.168.1.5", xff_header="192.168.1.50")
        assert security.check_access(resolved, access_type=4) is True

    @pytest.mark.config({"verify_xff_header": True, "inet_exposure": 5, "username": "u", "password": "p"})
    def test_login_is_not_bypassed_by_a_split_header(self):
        """The same bypass reached through login_bypassed(), which is what turns it into
        entry without a password."""

        assert security.login_bypassed(proxied_request("127.0.0.1", xff_header=["", "8.8.8.8"])) is False


class TestClientAddressInfo:
    """The client address goes into log lines as host:port, so an IPv6 address has to
    be bracketed: ::ffff:127.0.0.1:55170 gives no clue where the address stops."""

    @pytest.mark.config({"verify_xff_header": False})
    @pytest.mark.parametrize(
        "remote_ip, expected",
        [
            ("127.0.0.1", "127.0.0.1:55170 [-]"),
            ("10.11.12.13", "10.11.12.13:55170 [-]"),
            ("::1", "[::1]:55170 [-]"),
            # Dual-stack listener reporting an IPv4 client
            ("::ffff:127.0.0.1", "[::ffff:127.0.0.1]:55170 [-]"),
            ("2001:470:1:332::152", "[2001:470:1:332::152]:55170 [-]"),
            # Unknown client, request.client was None
            ("", ":55170 [-]"),
        ],
    )
    def test_brackets_ipv6(self, remote_ip, expected):
        request = mock_request(remote_ip=remote_ip, remote_port=55170)
        assert security.client_address_info(request) == expected

    @pytest.mark.parametrize("user_agent", ["curl/8.0", None, ""])
    @pytest.mark.config({"verify_xff_header": False})
    def test_always_ends_with_a_user_agent(self, user_agent):
        """sanitize_line() only recognises a remote label that ends in a bracketed
        user-agent, and a label it does not recognise is not redacted at all. The brackets
        therefore have to hold something even when the request sent no user-agent."""
        headers = {"User-Agent": user_agent} if user_agent is not None else None
        request = mock_request(remote_ip="8.8.8.8", remote_port=55170, headers=headers)
        info = security.client_address_info(request)
        assert info.endswith(f" [{user_agent or '-'}]")
        assert api.sanitize_line(f"Refused connection from: {info}".encode()).count(b"<REMOVED>") == 1

    @pytest.mark.config({"verify_xff_header": True})
    def test_includes_forwarded_chain(self):
        request = mock_request(remote_ip="::1", remote_port=55170, headers={"X-Forwarded-For": "8.7.6.5, ::1"})
        assert security.client_address_info(request) == "[::1]:55170 (X-Forwarded-For: 8.7.6.5, ::1) [-]"

    @pytest.mark.config({"verify_xff_header": False})
    def test_omits_forwarded_chain_when_not_verified(self):
        """Without verify_xff_header the header is not trusted, so it is not reported"""
        request = mock_request(remote_ip="::1", remote_port=55170, headers={"X-Forwarded-For": "8.7.6.5"})
        assert security.client_address_info(request) == "[::1]:55170 [-]"


class TestUseSecureCookies:
    """The Secure attribute must follow the connection the request actually arrived on,
    including TLS terminated by a trusted reverse proxy in front of SABnzbd."""

    @staticmethod
    def make_request(scheme: str, host: str | None = "sab.example.com", server=("127.0.0.1", 8080)) -> Request:
        headers = [(b"host", host.encode())] if host is not None else []
        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/",
                "query_string": b"",
                "scheme": scheme,
                "headers": headers,
                "client": ("127.0.0.1", 12345),
                "server": server,
            }
        )

    @pytest.mark.config({"enable_https": False})
    @pytest.mark.parametrize(
        "scheme, host, server, expected",
        [
            ("http", "sab.example.com", ("127.0.0.1", 8080), False),
            ("https", "sab.example.com", ("127.0.0.1", 8080), True),
            # No Host header: the scheme must still decide the flag
            ("https", None, ("127.0.0.1", 8080), True),
            # An IPv6 listen address leaves the URL unparseable, the scheme is unaffected
            ("https", None, ("::ffff:127.0.0.1", 8080), True),
            ("https", "1234:5678::1:8080", ("::1", 8080), True),
            # Neither a Host header nor an address: the URL is relative and has no
            # scheme at all, which must not silently drop the Secure attribute
            ("https", None, None, True),
            ("http", None, None, False),
        ],
    )
    def test_follows_request_scheme(self, scheme, host, server, expected):
        assert security.use_secure_cookies(self.make_request(scheme, host, server)) is expected

    @pytest.mark.config({"enable_https": True, "https_port": "9090"})
    def test_https_enabled_follows_request_scheme(self):
        """HTTP stays available next to a separate HTTPS port, a Secure cookie would never be stored there"""
        assert security.use_secure_cookies(self.make_request("http")) is False
        assert security.use_secure_cookies(self.make_request("https")) is True

    @pytest.mark.config({"enable_https": False})
    def test_scheme_from_trusted_proxy(self):
        """X-Forwarded-Proto from a trusted proxy is resolved into the scope by
        uvicorn, so a proxy terminating TLS still gets the Secure attribute."""

        captured = {}

        async def asgi_app(scope, receive, send):
            captured["secure"] = security.use_secure_cookies(Request(scope))

        def run(remote_ip: str):
            middleware = ProxyHeadersMiddleware(asgi_app, trusted_hosts=xff_trusted_networks())
            scope = {
                "type": "http",
                "method": "GET",
                "path": "/",
                "query_string": b"",
                "scheme": "http",
                "client": (remote_ip, 12345),
                "server": ("127.0.0.1", 8080),
                "headers": [(b"host", b"sab.example.com"), (b"x-forwarded-proto", b"https")],
            }
            run_async(middleware(scope, None, None))
            return captured["secure"]

        # Trusted proxy: the forwarded scheme is honoured
        assert run("127.0.0.1") is True
        # Untrusted peer: the header must be ignored, so no Secure on a plain connection
        assert run("8.7.6.5") is False
