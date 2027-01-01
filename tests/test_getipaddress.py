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
tests.test_getipaddress - Testing SABnzbd IP address lookups
"""

import socket
import threading
import urllib.parse
import urllib.request

import pytest
import socks
from werkzeug import Request, Response

import sabnzbd.cfg as cfg
import sabnzbd.getipaddress as getipaddress
from sabnzbd.get_addrinfo import AddrInfo
from sabnzbd.getipaddress import dnslookup, local_ipv4, public_ipv4, public_ipv6
from sabnzbd.misc import is_ipv4_addr

SELFTEST_HOST = "localhost"

# What the local server reports as the public IP addresses (documentation prefixes)
LOCAL_PUBLIC_IPV4 = "192.0.2.1"
LOCAL_PUBLIC_IPV6 = "2001:db8::1"
ANSWERS = {b"ipv4test": LOCAL_PUBLIC_IPV4, b"ipv6test": LOCAL_PUBLIC_IPV6}


def _selftest_handler(request: Request) -> Response:
    """Answer like the selftest host: the public IP of the client, only when addressed by the selftest hostname"""
    if request.headers.get("Host") != SELFTEST_HOST or request.query_string not in ANSWERS:
        return Response(status=404)
    return Response(ANSWERS[request.query_string])


@pytest.fixture
def selftest_server(httpserver, monkeypatch):
    """Local webserver taking the place of the selftest host, so the tests never touch the real one"""
    httpserver.expect_request("/").respond_with_handler(_selftest_handler)
    monkeypatch.setattr(cfg.selftest_host, "get", lambda: SELFTEST_HOST)

    def local_addrinfo(host, port, timeout, family):
        # Report an address of the requested family, the request is redirected to the local server below
        ip = "::1" if family == socket.AF_INET6 else "127.0.0.1"
        return AddrInfo(family, socket.SOCK_STREAM, 0, host, (ip, httpserver.port))

    real_urlopen = urllib.request.urlopen

    def local_urlopen(req, *args, **kwargs):
        # Send the request to the local server, but keep the path, query and headers
        req.full_url = urllib.parse.urlunparse(
            urllib.parse.urlparse(req.full_url)._replace(netloc=f"{httpserver.host}:{httpserver.port}")
        )
        return real_urlopen(req, *args, **kwargs)

    monkeypatch.setattr(getipaddress, "get_fastest_addrinfo", local_addrinfo)
    monkeypatch.setattr(urllib.request, "urlopen", local_urlopen)
    return httpserver


class TestGetIpAddress:
    def test_dnslookup(self, selftest_server):
        assert dnslookup()

    def test_dnslookup_timeout(self, selftest_server, monkeypatch):
        release = threading.Event()
        monkeypatch.setattr(getipaddress, "DEF_NETWORKING_SHORT_TIMEOUT", 0.1)
        monkeypatch.setattr(socket, "getaddrinfo", lambda *args: release.wait(10))
        try:
            assert not dnslookup()
        finally:
            release.set()

    def test_public_ipv4(self, selftest_server):
        # Force a fresh lookup, an earlier test could have filled the cache
        assert getipaddress.public_ip(family=socket.AF_INET, force=True) == LOCAL_PUBLIC_IPV4
        assert len(selftest_server.log) == 1

        # Next call is served from the cache
        assert public_ipv4() == LOCAL_PUBLIC_IPV4
        assert len(selftest_server.log) == 1

    def test_public_ipv4_needs_an_address(self, selftest_server, monkeypatch):
        monkeypatch.setitem(ANSWERS, b"ipv4test", "<html>Blocked</html>")
        assert getipaddress.public_ip(family=socket.AF_INET, force=True) is None

    def test_local_ipv4(self, monkeypatch):
        """Found without using the proxy, this needs a network but sends nothing"""

        def proxied_socket(*args, **kwargs):
            raise OSError("Should not use the proxy")

        monkeypatch.setattr(socks.socksocket, "default_proxy", (socks.SOCKS5, "127.0.0.1", 1, True, None, None))
        monkeypatch.setattr(socket, "socket", proxied_socket)
        assert is_ipv4_addr(local_ipv4())

    def test_public_ipv6(self, selftest_server, monkeypatch):
        """Not every system has IPv6, so the local address is made up"""
        for local_address, answer, expected in (
            ("2001:db8::2", LOCAL_PUBLIC_IPV6, LOCAL_PUBLIC_IPV6),
            # Without an answer a local address that is not private is the public one
            ("2001:db8::2", "", "2001:db8::2"),
            ("fd00::2", "", None),
            # Link-local only or no IPv6, so there is nothing to ask
            ("fe80::2", LOCAL_PUBLIC_IPV6, None),
            (None, LOCAL_PUBLIC_IPV6, None),
        ):
            monkeypatch.setitem(ANSWERS, b"ipv6test", answer)
            monkeypatch.setattr(getipaddress, "local_ipv6", lambda address=local_address: address)
            # Nothing is kept from the previous lookup
            getipaddress.public_ip(family=socket.AF_INET6, force=True)
            assert public_ipv6() == expected, (local_address, answer)
