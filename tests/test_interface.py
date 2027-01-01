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
tests.test_interface - Testing functions in interface.py
"""

import builtins
import inspect
import json
import logging
import logging.config
import os
import re
import socket
import ssl
import urllib.request
from typing import Optional
import pytest
from unittest.mock import Mock, patch
from starlette.datastructures import Headers, QueryParams
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
import uvicorn
from uvicorn.lifespan import on as lifespan_on
from uvicorn.protocols.http import h11_impl, httptools_impl
from uvicorn.server import ServerState

import sabnzbd
import sabnzbd.cfg as cfg
import sabnzbd.security as security
from sabnzbd import interface
from sabnzbd.misc import (
    bind_web_socket,
    create_https_certificates,
)

from tests.testhelper import (
    anonymous_csrf,
    api_request,
    config_save_middleware,
    mock_request,
    page_post,
    set_csrf_header,
    store_session,
    run_async,
)


def run_get_request_params(method, query_string="", body=b"", content_type=None, merge_query=False):
    """Drive interface.get_request_params with a real Starlette Request"""
    headers = [(b"content-type", content_type.encode())] if content_type else []
    scope = {
        "type": "http",
        "method": method,
        "query_string": query_string.encode(),
        "headers": headers,
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    request = Request(scope, receive)
    return run_async(interface.get_request_params(request, merge_query=merge_query))


FORM = "application/x-www-form-urlencoded"


class TestGetRequestParams:
    """The /api route must expose GET and POST arguments identically to CherryPy"""

    def test_api_duplicate_key_first_wins(self):
        """A GET and a form POST must dispatch a repeated key the same way, as CherryPy did"""
        get_params = run_get_request_params("GET", "mode=queue&mode=version", merge_query=True)
        post_params = run_get_request_params(
            "POST", "mode=queue&mode=version", body=b"nzbname=x", content_type=FORM, merge_query=True
        )
        assert get_params.get("mode") == post_params.get("mode") == "queue"

    def test_api_body_wins_over_query(self):
        """On a form POST the body value replaces the query value for the same key"""
        params = run_get_request_params(
            "POST",
            "mode=version&nzbname=query&apikey=K",
            body=b"mode=addfile&nzbname=body",
            content_type=FORM,
            merge_query=True,
        )
        assert params.get("mode") == "addfile"
        assert params.get("nzbname") == "body"
        assert params.get("apikey") == "K"

    def test_api_query_only_multi_value_key_preserved(self):
        """A genuinely multi-valued key supplied only in the query keeps every value"""
        params = run_get_request_params(
            "POST", "keyword=a&keyword=b", body=b"section=misc", content_type=FORM, merge_query=True
        )
        assert params.getlist("keyword") == ["a", "b"]

    def test_api_bodyless_post_uses_query(self):
        """An /api POST without a form body falls back to the query string"""
        params = run_get_request_params("POST", "mode=queue&apikey=K", merge_query=True)
        assert params.get("mode") == "queue"
        assert params.get("apikey") == "K"

    def test_page_post_ignores_query_string(self):
        """Or a cross-site form could put the CSRF token in the URL"""
        params = run_get_request_params("POST", "csrf_token=smuggled", body=b"field=value", content_type=FORM)
        assert params.get("field") == "value"
        assert params.get("csrf_token") is None


class TestCheckHostname:
    def test_without_login(self):
        for hostname, allowed in (
            ("not_me", False),
            ("", False),
            ("100.100.100.100", True),
            ("100.100.100.100:8080", True),
            ("test.local", True),
            ("test.local:8080", True),
            ("test.local.", True),
            ("localhost", True),
            ("[2001:db8:3333:4444:5555:6666:7777:8888]", True),
            ("[2001:db8:3333:4444:5555:6666:7777:8888]:8080", True),
            ("[::ffff:127.0.0.1]:8080", True),
            # IPv6 without brackets (RFC 7230), as there is no telling where the port begins
            ("2001:db8:3333:4444:5555:6666:7777:8888", False),
            ("1234:5678::1:8080", False),
            ("::ffff:127.0.0.1:8080", False),
            ("bla:bla:1234", False),
        ):
            assert interface.check_hostname(mock_request(headers={"Host": hostname})) is allowed, hostname

    @pytest.mark.config({"username": "foo", "password": "bar"})
    def test_with_auth(self):
        """A login is required anyway, so any hostname is fine"""
        bad_request = mock_request(headers={"Host": "not_me"})
        assert interface.check_hostname(bad_request) is True

    @pytest.mark.config({"username": "foo", "password": "bar", "inet_exposure": 5})
    def test_with_auth_bypassed(self):
        """Hostname check still applies to local clients when only external access requires login"""
        for remote_ip in ("127.0.0.1", "192.168.1.10"):
            assert interface.check_hostname(mock_request(headers={"Host": "not_me"}, remote_ip=remote_ip)) is False
            assert interface.check_hostname(mock_request(headers={"Host": "localhost"}, remote_ip=remote_ip)) is True

        # External clients must log in
        assert interface.check_hostname(mock_request(headers={"Host": "not_me"}, remote_ip="8.8.8.8")) is True

    @pytest.mark.config({"host_whitelist": "test.com, not_evil"})
    def test_whitelist(self):
        for hostname, allowed in (("test.com", True), ("not_evil", True), ("evil.com", False)):
            assert interface.check_hostname(mock_request(headers={"Host": hostname})) is allowed, hostname


async def empty_app(scope, receive, send):
    """Minimal ASGI app, replying to anything that does reach it"""
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b""})


def is_client_error(record: logging.LogRecord) -> bool:
    """Was this record logged by uvicorn because of client behavior?"""
    return record.getMessage().startswith(interface.UvicornNoiseFilter.CLIENT_ERRORS)


def feed_raw_request(protocol_class, data: bytes):
    """Hand raw bytes to a real uvicorn HTTP protocol, so it logs whatever it
    makes of them, just like it would for an actual connection."""

    async def _run():
        # log_config=None: the logging setup under test is applied by the fixture
        config = uvicorn.Config(app=empty_app, log_config=None)
        config.load()
        protocol = protocol_class(config=config, server_state=ServerState(), app_state={})
        transport = Mock()
        transport.get_extra_info = lambda name, default=None: ("127.0.0.1", 12345) if name == "peername" else default
        protocol.connection_made(transport)
        protocol.data_received(data)

    run_async(_run())


class TestUvicornLogging:
    @pytest.fixture(autouse=True)
    def uvicorn_logging(self):
        """Apply the logging configuration that SABnzbd hands to uvicorn and
        restore the previous state afterwards, so other tests are unaffected."""
        loggers = [logging.getLogger(name) for name in ("uvicorn", "uvicorn.error", "uvicorn.access")]
        saved = [(logger.level, logger.propagate, logger.handlers[:], logger.filters[:]) for logger in loggers]
        logging.config.dictConfig(interface.uvicorn_logging_config())
        yield
        for logger, (level, propagate, handlers, filters) in zip(loggers, saved):
            logger.setLevel(level)
            logger.propagate = propagate
            logger.handlers = handlers
            logger.filters = filters

    @pytest.mark.parametrize("protocol_class", [h11_impl.H11Protocol, httptools_impl.HttpToolsProtocol])
    @pytest.mark.parametrize(
        "raw_request",
        [
            # Not HTTP at all, as sent by port scanners and misdirected clients
            b"\x16\x03\x01\x00\xf4\x01\x00\x00\xf0\x03\x03",
            # Valid HTTP, but asking for an upgrade we do not support
            b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: upgrade\r\nUpgrade: h2c\r\n\r\n",
        ],
    )
    def test_client_errors_are_not_warnings(self, protocol_class, raw_request, caplog):
        # A handler that only wants INFO and up, just like the console and logfile
        # handlers when debug logging is off, must not see the message at all
        caplog.set_level(logging.INFO)
        feed_raw_request(protocol_class, raw_request)
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
        assert not [record for record in caplog.records if is_client_error(record)]

    @pytest.mark.parametrize("protocol_class", [h11_impl.H11Protocol, httptools_impl.HttpToolsProtocol])
    def test_client_errors_are_kept_for_debug_logging(self, protocol_class, caplog):
        caplog.set_level(logging.DEBUG)
        feed_raw_request(protocol_class, b"\x16\x03\x01\x00\xf4\x01\x00\x00\xf0\x03\x03")
        assert [
            record
            for record in caplog.records
            if record.levelname == "DEBUG" and record.getMessage() == "Invalid HTTP request received."
        ]

    def test_lifecycle_messages_are_not_logged(self, caplog):
        # Starting and stopping is already logged by SABnzbd itself
        caplog.set_level(logging.INFO)
        logging.getLogger("uvicorn.error").info("Application startup complete.")
        assert not caplog.records

    def test_lifecycle_messages_are_kept_for_debug_logging(self, caplog):
        caplog.set_level(logging.DEBUG)
        logging.getLogger("uvicorn.error").info("Application startup complete.")
        assert [record for record in caplog.records if record.levelname == "DEBUG"]

    def test_failures_reported_by_sabnzbd_are_not_logged_twice(self, caplog):
        # SABnzbd logs its own error, including the reason, when the
        # web-interface fails to start, so this summary adds nothing
        caplog.set_level(logging.INFO)
        logging.getLogger("uvicorn.error").error("Application startup failed. Exiting.")
        assert not caplog.records

    def test_reason_for_a_failed_start_still_propagates(self, caplog):
        caplog.set_level(logging.INFO)
        logging.getLogger("uvicorn.error").error("Exception in 'lifespan' protocol")
        assert [record for record in caplog.records if record.levelno == logging.ERROR]

    def test_real_warnings_still_propagate(self, caplog):
        caplog.set_level(logging.INFO)
        logging.getLogger("uvicorn.error").warning("Exceeded concurrency limit.")
        logging.getLogger("uvicorn.error").error("Exception in ASGI application")
        assert [record for record in caplog.records if record.levelno == logging.WARNING]
        assert [record for record in caplog.records if record.levelno == logging.ERROR]

    def test_filtered_messages_still_used_by_uvicorn(self):
        """Guard against uvicorn rewording the messages we filter on"""
        uvicorn_source = "".join(inspect.getsource(module) for module in (h11_impl, httptools_impl, lifespan_on))
        for message in interface.UvicornNoiseFilter.CLIENT_ERRORS + interface.UvicornNoiseFilter.REPORTED_FAILURES:
            assert message in uvicorn_source


@pytest.mark.config({"username": "", "password": "", "inet_exposure": 0, "api_warnings": True})
class TestStaleTokenIsNotAWarning:
    def _levels(self, caplog, run) -> set:
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=""):
            run()
        return {record.levelname for record in caplog.records}

    def test_api_call_with_a_stale_token_is_only_info(self, session_store, caplog):
        request = mock_request(params={"mode": "queue", "name": ""}, csrf="f0" * 32)
        levels = self._levels(caplog, lambda: interface.check_apikey(request))
        assert "WARNING" not in levels
        assert "INFO" in levels

    def test_api_call_with_no_token_still_warns(self, session_store, caplog):
        request = api_request(None, with_token=False)
        levels = self._levels(caplog, lambda: interface.check_apikey(request))
        assert "WARNING" in levels

    def test_page_post_with_a_stale_token_is_only_info(self, session_store, caplog):
        request = page_post(csrf="f0" * 32)
        levels = self._levels(caplog, lambda: config_save_middleware().denied_response(request))
        assert "WARNING" not in levels
        assert "INFO" in levels

    def test_cross_site_page_post_still_warns(self, session_store, caplog):
        levels = self._levels(caplog, lambda: config_save_middleware().denied_response(page_post()))
        assert "WARNING" in levels


@pytest.mark.config({"username": "", "password": "", "inet_exposure": 0})
class TestApiCsrf:
    """A cookie-authorized API call must echo its session's CSRF token in a header; with the
    login bypassed the token stands alone, bound to a stable identity and carrying no cookie"""

    def _status(self, request) -> Optional[int]:
        response = interface.check_apikey(request)
        return response.status_code if response else None

    def test_token_without_cookie_authorizes(self, session_store):
        assert self._status(api_request(None)) is None

    def test_missing_token_is_forbidden(self, session_store):
        """403, not 401: a reload cannot conjure up a header the client never sends"""
        assert self._status(api_request(None, with_token=False)) == 403

    def test_stale_token_asks_for_a_reload(self, session_store):
        """401, because a reload does fix this one: a page from before a key rotation"""
        request = mock_request(params={"mode": "queue", "name": ""}, csrf="f0" * 32)
        assert self._status(request) == 401

    def test_apikey_still_works_alongside_a_cookie(self, session_store):
        """The cookie check must fall through to the key, never reject on its own"""
        request = mock_request("f0" * 32, params={"mode": "queue", "name": "", "apikey": cfg.api_key()})
        assert self._status(request) is None
        # ...and with no cookie at all, which is how 3rd-party clients call it
        assert self._status(mock_request(params={"mode": "queue", "name": "", "apikey": cfg.api_key()})) is None

    def test_no_mode_is_exempt(self, session_store):
        """There is no carve-out list, including showlog"""
        assert self._status(api_request(None, mode="showlog", with_token=False)) == 403
        assert self._status(api_request(None, mode="showlog")) is None

    def test_token_outside_the_header_is_not_accepted(self, session_store):
        """This route merges the query string into its params; page routes still take the field"""
        as_parameter = mock_request(params={"mode": "queue", "name": "", security.CSRF_FIELD: anonymous_csrf()})
        assert self._status(as_parameter) == 403
        # The same token in the header is what the frontend sends, and it is accepted
        assert self._status(api_request(None)) is None

    def test_wrong_apikey_is_refused(self, session_store):
        key = cfg.api_key()
        # A prefix of the real key is no better than any other wrong key
        for wrong in (key[:-1], key[:1], "", "x" * len(key)):
            request = mock_request(params={"mode": "queue", "name": "", "apikey": wrong})
            assert self._status(request) == 403, wrong

    @pytest.mark.parametrize("credentials", [("", ""), ("user", "pass")])
    @pytest.mark.config(
        lambda params: {
            "username": params["credentials"][0],
            "password": params["credentials"][1],
            "inet_exposure": 0,
            "api_warnings": True,
        }
    )
    def test_apikey_does_not_open_the_page_routes(self, session_store, credentials):
        """Refused the same way whether or not credentials are configured, and never with a redirect to the login form"""
        request = page_post()
        request.state.params = {"apikey": cfg.api_key()}
        request.query_params = QueryParams("")

        response = config_save_middleware().denied_response(request)
        assert response is not None
        assert response.status_code == 403
        assert b"only accepted on /api" in response.body

    @pytest.mark.config({"username": "user", "password": "pass", "inet_exposure": 0})
    def test_stray_apikey_does_not_break_a_valid_session(self, session_store):
        store_session(session_store, "login-token")
        request = page_post("login-token", csrf=security.csrf_token_for("login-token"))
        request.state.params = {security.CSRF_FIELD: security.csrf_token_for("login-token")}
        request.query_params = QueryParams("apikey=" + cfg.api_key())
        assert config_save_middleware().denied_response(request) is None


def call_route(route: str | Route, method="GET", query="", cookie="", csrf="") -> Response:
    """The response of a route as it was registered, so with all of its checks"""
    if isinstance(route, str):
        route = next(item for item in interface.INTERFACE_ROUTES if item.path == route)
    headers = {"host": "127.0.0.1:8080"}
    if cookie:
        headers["cookie"] = f"{security.SESSION_COOKIE_USER}={cookie}"
    if csrf:
        headers[security.CSRF_HEADER] = csrf
    scope = {
        "type": "http",
        "method": method,
        "path": route.path,
        "query_string": query.encode(),
        "headers": Headers(headers).raw,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8080),
        "scheme": "http",
    }
    messages = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    run_async(route.handle(scope, receive, send))
    response = Response(b"".join(message.get("body", b"") for message in messages), messages[0]["status"])
    response.raw_headers = messages[0]["headers"]
    return response


class TestRoutes:
    @pytest.mark.config({"api_key": "the_api_key", "nzb_key": "the_nzb_key", "api_warnings": True})
    def test_api_needs_a_key(self, session_store):
        for query, status, text in (
            ("mode=version", 200, sabnzbd.__version__),
            ("mode=auth", 200, "apikey"),
            ("mode=get_cats", 403, "API Key Required"),
            ("mode=get_cats&apikey=wrong", 403, "API Key Incorrect"),
            ("mode=get_cats&apikey=the_api_key", 200, "movies"),
            # The NZB-key is only valid for adding NZBs
            ("mode=get_cats&apikey=the_nzb_key", 403, "API Key Incorrect"),
            ("mode=addfile", 403, "API Key Required"),
            ("mode=addfile&apikey=the_nzb_key", 200, "expects one parameter"),
        ):
            response = call_route("/api", query=query)
            assert (response.status_code, text in response.body.decode()) == (status, True), query

    @pytest.mark.config({"username": "user", "password": "pass", "inet_exposure": 0})
    def test_log_needs_a_login(self, session_store):
        response = call_route("/log", "POST")
        assert response.status_code == 302
        assert response.headers["location"].endswith("/login")
        # A cross-site link could request it with a GET
        assert call_route("/log").status_code == 405

    @pytest.mark.config({"configlock": True, "api_warnings": True})
    def test_config_lock(self, session_store):
        routes = [route for route in interface.INTERFACE_ROUTES if route.path.startswith(("/config", "/wizard"))]
        assert routes
        for route in routes:
            response = call_route(route, "POST" if "POST" in route.methods else "GET")
            assert response.status_code == 403, route.path
            assert b"Configuration locked" in response.body, route.path

    @pytest.mark.config({"username": "user", "password": "pass", "inet_exposure": 0})
    def test_logout_ends_the_session(self, session_store):
        token_hash = store_session(session_store, "login-token")
        response = call_route("/logout", "POST", cookie="login-token", csrf=security.csrf_token_for("login-token"))
        assert response.status_code == 302
        assert session_store.get(token_hash) is None
        assert response.headers["set-cookie"].startswith(security.SESSION_COOKIE_USER + '="";')

    def test_server_has_to_be_reachable_from_outgoing_ip(self, monkeypatch):
        monkeypatch.setattr(sabnzbd, "Downloader", Mock(), raising=False)
        with socket.create_server(("127.0.0.1", 0)) as server, patch.object(interface.config, "save_config") as save:
            params = {"host": "127.0.0.1", "port": str(server.getsockname()[1]), "enable": "1"}
            cfg.outgoing_nntp_ip.set("192.0.2.1")
            result = json.loads(interface.handle_server(params).body)
        save.assert_not_called()
        assert "is not valid" in result["error"]


# The kinds of session cookie a page POST can arrive with, resolved once the test's
# credentials are in place
COOKIE_NONE = "none"
COOKIE_LOGIN = "login"
COOKIE_FORGED = "forged"


def cookie_of_kind(kind: str, store) -> Optional[str]:
    if kind == COOKIE_NONE:
        return None
    if kind == COOKIE_FORGED:
        return "f0" * 32
    store_session(store, "login-token")
    return "login-token"


# The CSRF token a page POST can arrive with, relative to the identity it presents
TOKEN_NONE = "none"
TOKEN_MATCHING = "matching"
TOKEN_WRONG = "wrong"


def apply_token_of_kind(kind: str, request):
    """Set the request's CSRF header to the given kind, relative to its own identity"""
    if kind == TOKEN_MATCHING:
        set_csrf_header(request, security.csrf_token_for(security.csrf_identity(request)))
    elif kind == TOKEN_WRONG:
        set_csrf_header(request, "f0" * 32)


class TestPagePostCsrf:

    @pytest.mark.parametrize(
        "credentials, inet_exposure, cookie, token, allowed",
        [
            # Login bypassed: there is no cookie, so the CSRF token alone gates the POST
            (("", ""), 0, COOKIE_NONE, TOKEN_NONE, False),
            (("", ""), 0, COOKIE_NONE, TOKEN_MATCHING, True),
            (("", ""), 0, COOKIE_NONE, TOKEN_WRONG, False),
            (("", ""), 5, COOKIE_NONE, TOKEN_NONE, False),
            # Credentials with the login enforced: a valid session cookie is required
            (("user", "pass"), 0, COOKIE_NONE, TOKEN_NONE, False),
            # A matching token with no session cookie still fails the login check
            (("user", "pass"), 0, COOKIE_NONE, TOKEN_MATCHING, False),
            (("user", "pass"), 0, COOKIE_LOGIN, TOKEN_MATCHING, True),
            (("user", "pass"), 0, COOKIE_LOGIN, TOKEN_NONE, False),
            # A forged cookie is no session, even with the token that matches its identity
            (("user", "pass"), 0, COOKIE_FORGED, TOKEN_MATCHING, False),
            # inet_exposure 5: the login is waived for local clients, so no cookie is needed
            (("user", "pass"), 5, COOKIE_NONE, TOKEN_NONE, False),
            (("user", "pass"), 5, COOKIE_NONE, TOKEN_MATCHING, True),
            # ...without locking out a local client who does hold a real login session
            (("user", "pass"), 5, COOKIE_LOGIN, TOKEN_MATCHING, True),
        ],
    )
    @pytest.mark.config(
        lambda params: {
            "username": params["credentials"][0],
            "password": params["credentials"][1],
            "inet_exposure": params["inet_exposure"],
        }
    )
    def test_config_save_post(self, session_store, credentials, inet_exposure, cookie, token, allowed):
        request = page_post(cookie_of_kind(cookie, session_store))
        apply_token_of_kind(token, request)
        response = config_save_middleware().denied_response(request)
        assert (response is None) is allowed

    @pytest.mark.config({"username": "", "password": "", "inet_exposure": 0})
    def test_token_accepted_as_form_field(self, session_store):
        """A form that navigates cannot set a header, so the body is accepted too"""
        allowed = page_post(None, csrf_field=anonymous_csrf())
        assert config_save_middleware().denied_response(allowed) is None
        denied = page_post(None, csrf_field="f0" * 32)
        assert config_save_middleware().denied_response(denied) is not None

    @pytest.mark.config({"username": "user", "password": "pass", "inet_exposure": 5})
    def test_token_is_bound_to_its_own_session(self, session_store):
        store_session(session_store, "login-token")

        # A login session's cookie carrying the anonymous token (the wrong identity) is refused
        login_with_anonymous_token = page_post("login-token", csrf=anonymous_csrf())
        assert config_save_middleware().denied_response(login_with_anonymous_token) is not None

        # And the login token presented with no cookie (the anonymous identity) is refused
        no_cookie_with_login_token = page_post(None, csrf=security.csrf_token_for("login-token"))
        assert config_save_middleware().denied_response(no_cookie_with_login_token) is not None

    @pytest.mark.config({"username": "user", "password": "pass", "inet_exposure": 5})
    def test_external_client_still_needs_login(self, session_store):
        """The waiver is local-only: an external POST gets no help from the CSRF token"""
        request = page_post(None, remote_ip="9.8.7.6", csrf=anonymous_csrf())
        assert config_save_middleware().denied_response(request) is not None

    @pytest.mark.config({"username": "user", "password": "pass", "inet_exposure": 0})
    def test_session_is_looked_up_once_per_request(self, session_store):
        store_session(session_store, "login-token")
        request = page_post("login-token", csrf=security.csrf_token_for("login-token"))

        with patch.object(sabnzbd.SessionStore, "get", wraps=sabnzbd.SessionStore.get) as get_session:
            assert config_save_middleware().denied_response(request) is None
        assert get_session.call_count == 1

    @pytest.mark.config({"username": "", "password": "", "inet_exposure": 0})
    def test_get_is_not_guarded(self, session_store):
        """A first visit has no token yet, so rendering a page must not require one"""
        assert config_save_middleware().denied_response(mock_request()) is None


class TestRenderedToken:
    """The token a page renders is the one that authorizes its next POST"""

    def _rendered(self, cookie: str = "") -> str:
        def page(request):
            return Response(request.state.csrf_token)

        middleware = [Middleware(interface.ParamsMiddleware), Middleware(interface.SecurityMiddleware)]
        response = call_route(Route("/page", page, middleware=middleware), cookie=cookie)
        assert response.status_code == 200
        # Only the login form starts a session
        assert "set-cookie" not in response.headers
        return response.body.decode()

    @pytest.mark.config({"username": "", "password": ""})
    def test_bypassed_binds_to_the_stable_identity(self, session_store):
        # No cookie is needed: the token binds to the stable anonymous identity
        assert self._rendered() == anonymous_csrf()

    @pytest.mark.config({"username": "user", "password": "pass", "inet_exposure": 0})
    def test_login_session_binds_to_its_cookie(self, session_store):
        store_session(session_store, "login-token")
        assert self._rendered("login-token") == security.csrf_token_for("login-token")

    @pytest.mark.config({"username": "user", "password": "pass", "inet_exposure": 5})
    def test_login_session_while_login_waived(self, session_store):
        store_session(session_store, "login-token")
        assert self._rendered("login-token") == security.csrf_token_for("login-token")

    @pytest.mark.config({"username": "", "password": ""})
    def test_rendered_token_authorizes_the_next_post(self, session_store):
        rendered = self._rendered()
        request = page_post(None, csrf=rendered)
        assert config_save_middleware().denied_response(request) is None


@pytest.mark.config({"username": "user", "password": "pass", "inet_exposure": 0})
class TestGeneralConfigSave:
    @pytest.fixture
    def general_params(self, monkeypatch):
        monkeypatch.setattr(sabnzbd, "DIR_INTERFACES", os.path.join(os.path.dirname(__file__), "..", "interfaces"))
        params = {kw: interface.config.get_config("misc", kw)() for kw in interface.GENERAL_LIST}
        params.update(username=cfg.username(), password=cfg.password.get_stars())
        return params

    @pytest.mark.parametrize("change_password", [False, True])
    def test_failed_save_preserves_credentials_and_session(self, session_store, general_params, change_password):
        store_session(session_store, "login-token")
        general_params.update(username="new-user", web_color="nonexistent-color-scheme")
        if change_password:
            general_params["password"] = "new-pass"
        request = mock_request("login-token", params=general_params, method="POST")
        with patch.object(interface.config, "save_config") as save_config:
            result = json.loads(interface.config_general_save(request).body)
        assert result["status"] is False
        assert result["error"] == "Unknown color scheme"
        save_config.assert_not_called()
        assert cfg.username() == "user"
        assert cfg.password() == "pass"
        assert security.validate_session(mock_request("login-token"))

    @pytest.mark.parametrize("changed", ["username", "password", "both", "neither"])
    def test_successful_save_handles_credential_changes(self, session_store, general_params, changed):
        store_session(session_store, "login-token")
        if changed in ("username", "both"):
            general_params["username"] = "new-user"
        if changed in ("password", "both"):
            general_params["password"] = "new-pass"
        request = mock_request("login-token", params=general_params, method="POST")
        with patch.object(interface.config, "save_config") as save_config:
            result = json.loads(interface.config_general_save(request).body)["value"]
        save_config.assert_called_once_with()
        assert result["success"] is True
        assert result["login_req"] is (changed != "neither")
        assert cfg.username() == ("new-user" if changed in ("username", "both") else "user")
        assert cfg.password() == ("new-pass" if changed in ("password", "both") else "pass")
        assert security.validate_session(mock_request("login-token")) is (changed == "neither")

    def test_general_form_keeps_username(self, monkeypatch, general_params):
        monkeypatch.setattr(interface, "build_header", lambda *args, **kwargs: {})
        monkeypatch.setattr(sabnzbd, "WEB_DIR_CONFIG", os.path.join(sabnzbd.DIR_INTERFACES, "Config", "templates"))
        with patch.object(interface, "template_filtered_response") as render:
            interface.index_config_general(mock_request())
        assert render.call_args.kwargs["search_list"]["username"] == "user"


class TestWizardLanguages:
    def test_missing_language_files(self, monkeypatch):
        """The wizard explains what to do when only English is available"""
        header = {name: lambda *args, **kwargs: "" for name in ("T", "url")}
        header |= dict.fromkeys(("active_lang", "color_scheme", "csrf_token", "cache_buster", "version"), "")
        monkeypatch.setattr(sabnzbd, "WIZARD_DIR", os.path.abspath("interfaces/wizard"))
        monkeypatch.setattr(interface, "build_header", lambda webdir, request: {"webdir": webdir, **header})

        for languages, hint in (([("en", "English")], True), ([("en", "English"), ("nl", "Nederlands")], False)):
            monkeypatch.setattr(interface, "list_languages", lambda: languages)
            page = interface.wizard_index(mock_request()).body.decode()
            assert 'value="en"' in page
            assert ("No language files detected" in page) is hint, languages


class TestConfigScheduling:
    def test_schedule_descriptions(self, monkeypatch):
        """The days and the value of every schedule are readable and translated"""
        monkeypatch.setattr(interface, "build_header", lambda *args, **kwargs: {})
        monkeypatch.setattr(sabnzbd, "WEB_DIR_CONFIG", "")
        monkeypatch.setitem(builtins.__dict__, "T", lambda text: "<%s>" % text)
        interface.config.ConfigServer("server", {"host": "host.test", "displayname": "My server"})
        interface.config.ConfigCat("1080p", {"order": 5})

        expected = {
            "1 0 6 1234567 pause ": ("<Daily>", "pause", ""),
            "1 0 6 * resume": ("<Daily>", "resume", ""),
            "1 0 6 12345 speedlimit 50": ("<Weekdays>", "speedlimit", "50%"),
            "1 0 6 67 speedlimit 4m": ("<Weekends>", "speedlimit", "4M"),
            "1 0 6 13 speedlimit 0": ("<Monday>, <Wednesday>", "speedlimit", "<off>"),
            "1 0 6 2 enable_server server": ("<Tuesday>", "enable_server", '"My server"'),
            "1 0 6 2 disable_server gone": ("<Tuesday>", "disable_server", '"gone" <<< <Undefined server!>'),
            "1 0 6 2 pause_cat movies": ("<Tuesday>", "pause_cat", '"movies"'),
            "1 0 6 2 pause_cat 1080p": ("<Tuesday>", "pause_cat", '"1080p"'),
            "1 0 6 2 resume_cat no such": ("<Tuesday>", "resume_cat", '"no such" <<< <Incorrect parameter>'),
        }
        cfg.schedules.set(list(expected))
        with patch.object(interface, "template_filtered_response") as render:
            interface.config_scheduling_index(mock_request())
        schedules = render.call_args.kwargs["search_list"]["schedules"]
        assert {item["line"]: (item["days"], item["action"], item["value"]) for item in schedules} == expected

    def test_schedules_on_page(self, monkeypatch):
        """The form of every schedule has its state, and a name is escaped only once"""
        header = {"T": lambda text: text, "url": lambda *args, **kwargs: "", "rtl": False}
        header |= dict.fromkeys(
            ("active_lang", "cache_buster", "color_scheme", "confighelpuri", "csrf_token", "url_base", "version"), ""
        )
        monkeypatch.setattr(sabnzbd, "WEB_DIR_CONFIG", os.path.abspath("interfaces/Config/templates"))
        monkeypatch.setattr(interface, "build_header", lambda webdir, request: {"webdir": webdir, **header})
        interface.config.ConfigServer("server", {"host": "host.test", "displayname": "<b>"})

        for line, checked, description in (
            ("1 5 6 1 pause", True, ("06:05", "Monday", "sch-pause ")),
            (
                "0 30 16 67 enable_server server",
                False,
                ("16:30", "Weekends", "sch-enable_server &quot;&lt;b&gt;&quot;"),
            ),
        ):
            cfg.schedules.set([line])
            page = interface.config_scheduling_index(mock_request()).body.decode()
            assert '<input type="hidden" name="line" value="%s"/>' % line in page
            (checkbox,) = re.findall(r'<input type="checkbox" name="schedenabled" value="%s".*>' % line, page)
            assert ('checked="checked"' in checkbox) is checked, line
            texts = re.findall(r'<span class="(?:time|frequency|darkred)">(.*?)</span>', page)
            assert tuple(texts) == description

    def test_toggle_schedule(self, monkeypatch):
        """Only the schedule that was clicked changes"""
        monkeypatch.setattr(sabnzbd, "Scheduler", Mock(), raising=False)
        monkeypatch.setattr(interface.config, "save_config", Mock())
        for before, after in (("0", "1"), ("1", "0")):
            cfg.schedules.set(["1 5 6 1 resume", before + " 0 6 * pause_cat tv"])
            params = {"line": before + " 0 6 * pause_cat tv"}
            interface.config_scheduling_toggle(mock_request(method="POST", params=params))
            assert cfg.schedules() == ["1 5 6 1 resume", after + " 0 6 * pause_cat tv"], before


class TestThreadedServerHttpSockets:
    def test_http_sockets_served_without_tls(self, tmp_path):
        """One server can serve HTTPS and plain HTTP side by side, each request seeing its own scheme"""

        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": scope["scheme"].encode()})

        cert, key = os.path.join(tmp_path, "server.cert"), os.path.join(tmp_path, "server.key")
        create_https_certificates(cert, key)
        https_socket = bind_web_socket("127.0.0.1", 0)
        http_socket = bind_web_socket("127.0.0.1", 0)
        https_port, http_port = https_socket.getsockname()[1], http_socket.getsockname()[1]

        config = uvicorn.Config(app, lifespan="off", log_config=None, ssl_certfile=cert, ssl_keyfile=key)
        server = interface.ThreadedServer(config=config, sockets=[https_socket], http_sockets=[http_socket])
        try:
            server.run_in_thread()
            context = ssl._create_unverified_context()
            with urllib.request.urlopen("https://127.0.0.1:%s/" % https_port, timeout=5, context=context) as response:
                assert response.read() == b"https"
            with urllib.request.urlopen("http://127.0.0.1:%s/" % http_port, timeout=5) as response:
                assert response.read() == b"http"
        finally:
            server.stop()

    def test_http_socket_failure_is_reported(self):
        """The plain HTTP listeners are added after uvicorn marks itself started, so their failure must still count"""

        async def app(scope, receive, send):
            pass

        web_socket = bind_web_socket("127.0.0.1", 0)
        http_socket = bind_web_socket("127.0.0.1", 0)
        http_socket.close()

        config = uvicorn.Config(app, lifespan="off", log_config=None)
        server = interface.ThreadedServer(config=config, sockets=[web_socket], http_sockets=[http_socket])
        try:
            with pytest.raises(RuntimeError):
                server.run_in_thread()
        finally:
            server.stop()
