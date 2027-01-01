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
tests.test_get_addrinfo - Testing SABnzbd concurrent IP address testing implementation
"""

import socket
import sys
from types import SimpleNamespace

import pytest
from flaky import flaky

import sabnzbd.cfg as cfg
from sabnzbd.get_addrinfo import IPV6_MAPPING, AddrInfo, get_fastest_addrinfo
from sabnzbd.misc import is_ipv4_addr, is_ipv6_addr

# Addresses for documentation, nothing connects to them
IPV4_SLOW, IPV4_FAST, IPV6_MEDIUM, IPV6_MAPPED = "192.0.2.1", "192.0.2.2", "2001:db8::1", "2001:db8::2"
DNS = {
    "news.test": [IPV4_SLOW, IPV4_FAST, IPV6_MEDIUM],
    "news.eweka.nl": [IPV4_SLOW, IPV4_FAST],
    "news6.eweka.nl": [IPV6_MAPPED],
    "news.easynews.com": [IPV4_SLOW],
}
CONNECTION_TIMES = {IPV6_MAPPED: 0.01, IPV4_FAST: 0.02, IPV6_MEDIUM: 0.03, IPV4_SLOW: 0.04}


def fake_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    """As the real one, only the first result has the canonical name"""
    results = [(socket.AF_INET6 if ":" in ip else socket.AF_INET, type, 0, "", (ip, port)) for ip in DNS.get(host, [])]
    if not (results := [result for result in results if family in (0, result[0])]):
        raise socket.gaierror
    results[0] = (*results[0][:3], "canonical." + host, results[0][4])
    return results


class TestGetFastestAddrinfo:
    def test_fastest_address(self, monkeypatch):
        everything = {IPV4_SLOW, IPV4_FAST, IPV6_MEDIUM, IPV6_MAPPED}
        monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
        # Every result is in before the first check
        monkeypatch.setattr("sabnzbd.get_addrinfo.CONNECTION_RESULT_CHECK", 0)
        monkeypatch.setattr(
            "sabnzbd.get_addrinfo.threading",
            SimpleNamespace(Thread=lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args))),
        )
        for host, family, ipv6_staging, reachable, expected in (
            ("news.test", socket.AF_UNSPEC, False, everything, IPV4_FAST),
            ("news.test", socket.AF_UNSPEC, False, {IPV4_SLOW, IPV6_MEDIUM}, IPV6_MEDIUM),
            ("news.test", socket.AF_UNSPEC, False, {IPV4_SLOW}, IPV4_SLOW),
            ("news.test", socket.AF_INET6, False, everything, IPV6_MEDIUM),
            ("news.test", socket.AF_INET, False, {IPV6_MEDIUM, IPV4_SLOW}, IPV4_SLOW),
            ("news.test", socket.AF_UNSPEC, False, set(), None),
            ("unknown.test", socket.AF_UNSPEC, False, everything, None),
            # The IPv6 alternative is only used on request, and does not have to exist
            ("news.eweka.nl", socket.AF_UNSPEC, False, everything, IPV4_FAST),
            ("news.eweka.nl", socket.AF_UNSPEC, True, everything, IPV6_MAPPED),
            ("news.easynews.com", socket.AF_UNSPEC, True, everything, IPV4_SLOW),
        ):

            def fake_connect(results: list, addrinfo: AddrInfo, timeout, reachable=reachable):
                if addrinfo.ipaddress in reachable:
                    addrinfo.connection_time = CONNECTION_TIMES[addrinfo.ipaddress]
                    results.append(addrinfo)

            cfg.ipv6_staging.set(ipv6_staging)
            monkeypatch.setattr("sabnzbd.get_addrinfo.do_socket_connect", fake_connect)
            addrinfo = get_fastest_addrinfo(host, 119, timeout=0.01, family=family, force=True)
            case = (host, family, ipv6_staging, reachable)
            assert (addrinfo and addrinfo.ipaddress) == expected, case
            if addrinfo:
                # Every result has it, although only the first one is reported with it
                assert addrinfo.canonname.startswith("canonical."), case

    def test_only_an_open_port_is_reachable(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            port = server.getsockname()[1]
            assert get_fastest_addrinfo("127.0.0.1", port, timeout=0.05, force=True) is None
            server.listen()
            addrinfo = get_fastest_addrinfo("127.0.0.1", port, timeout=2, force=True)
            assert (addrinfo.ipaddress, addrinfo.port) == ("127.0.0.1", port)
            assert 0 <= addrinfo.connection_time < 2


@flaky
class TestConcurrentAddressTesting:
    """These need the internet"""

    def test_google_https(self):
        addrinfo = get_fastest_addrinfo("www.google.com", port=443)
        assert is_ipv4_addr(addrinfo.ipaddress) or is_ipv6_addr(addrinfo.ipaddress)
        assert "google" in addrinfo.canonname

    @pytest.mark.skipif(sys.platform.startswith("darwin"), reason="Resolves strangely on macOS CI")
    @pytest.mark.parametrize("hostname", IPV6_MAPPING.keys())
    def test_ipv6_mapping(self, hostname):
        # This test will let us remove hostnames from the mapping
        # once the providers add IPv6 to their main hostname
        with pytest.raises(socket.gaierror):
            # Print results for us to see the new information
            print(socket.getaddrinfo(hostname, 119, socket.AF_INET6, socket.SOCK_STREAM))
