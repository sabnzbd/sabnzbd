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
tests.test_downloader - Test the downloader connection state machine
"""

import selectors
import socket
import threading
import pytest
import time
from unittest import mock

import sabctools

import sabnzbd.cfg
from sabnzbd.constants import NNTP_BUFFER_SIZE
from sabnzbd.downloader import Server, Downloader
from sabnzbd.newswrapper import NewsWrapper
from sabnzbd.nzb import Article
from sabnzbd.get_addrinfo import AddrInfo
from tests.testhelper import wait_for


@pytest.fixture
def nntp_listener():
    """Connections are made without accepting them, a test does that to answer"""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(5)
        yield listener


@pytest.fixture
def mock_downloader(mocker):
    """Create a minimal mock Downloader for testing"""
    downloader = mock.Mock(spec=Downloader)
    downloader.selector = selectors.DefaultSelector()
    downloader.shutdown = False
    downloader.paused = False
    downloader.paused_for_postproc = False

    # Use real implementations for socket management
    downloader.add_socket = lambda nw: Downloader.add_socket(downloader, nw)
    downloader.remove_socket = lambda nw: Downloader.remove_socket(downloader, nw)
    downloader.finish_connect_nw = lambda nw, resp: Downloader.finish_connect_nw(downloader, nw, resp)
    downloader.reset_nw = lambda nw, *args, **kwargs: Downloader.reset_nw(downloader, nw, *args, **kwargs)

    sabnzbd.Downloader = downloader
    yield downloader
    del sabnzbd.Downloader


@pytest.fixture
def test_server(nntp_listener):
    """Create a Server pointing to the listener"""
    host, port = nntp_listener.getsockname()
    server = Server(
        server_id="test_server",
        displayname="Test Server",
        host=host,
        port=port,
        timeout=5,
        threads=0,  # Don't auto-create connections
        priority=0,
        use_ssl=False,
        ssl_verify=0,
        ssl_ciphers="",
        pipelining_requests=1,
    )
    server.addrinfo = AddrInfo(*socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)[0])
    return server


@pytest.fixture
def nw(test_server, mock_downloader):
    """Idle NewsWrapper"""
    nw = NewsWrapper(test_server, thrdnum=1)
    test_server.idle_threads.add(nw)
    yield nw
    if nw.nntp:
        nw.nntp.close(send_quit=False)


@pytest.fixture
def connection(nw, nntp_listener):
    """The server side of the connection of nw, which still has to read the welcome"""
    nw.init_connect()
    wait_for(lambda: nw.connected)
    # Wait for the data when reading
    nw.nntp.sock.settimeout(2)
    nw.blocking = True
    server_side, _ = nntp_listener.accept()
    with server_side:
        server_side.sendall(b"200 Welcome\r\n")
        yield server_side


class FinishedThread(threading.Thread):
    """Thread that is finished by the time start() returns"""

    def start(self):
        super().start()
        self.join(timeout=5)


@pytest.fixture
def instant_connect(monkeypatch):
    """Finish the connection attempt before the thread that started it continues"""
    monkeypatch.setattr("sabnzbd.newswrapper.Thread", FinishedThread)


@pytest.fixture
def ready_nw(test_server, mock_downloader):
    """Logged in NewsWrapper on a mocked socket, with nothing in flight"""
    mock_downloader.no_active_jobs.return_value = False
    mock_downloader.force_disconnect = False
    nw = NewsWrapper(test_server, thrdnum=1)
    nw.decoder = sabctools.Decoder(NNTP_BUFFER_SIZE)
    nw.nntp = mock.Mock(write_buffer=b"")
    nw.nntp.sock.send.side_effect = len
    nw.connected = nw.ready = True
    return nw


class TestConnectionStateMachine:
    """Test the init_connect / socket_connected / connected state transitions"""

    def test_connect_without_login(self, nw, connection):
        assert nw.ready is False
        nw.read()
        assert nw.connected is True
        assert nw.ready is True
        assert nw.next_request is None

    @pytest.mark.parametrize(
        "code, message, ready, active",
        [
            (281, "Welcome", True, True),
            (481, "Wrong password", False, False),
            # Only this connection is dropped
            (502, "Too many connections", False, True),
        ],
    )
    def test_login(self, nw, connection, test_server, mock_downloader, code, message, ready, active):
        test_server.username, test_server.password = "user", "secret"
        nw.read()
        assert nw.next_request == (b"authinfo user user\r\n", None)
        assert nw.ready is False

        nw.next_request = None
        assert mock_downloader.finish_connect_nw(nw, mock.Mock(status_code=381, message="Password?"))
        assert nw.next_request == (b"authinfo pass secret\r\n", None)
        assert nw.ready is False

        nw.next_request = None
        assert mock_downloader.finish_connect_nw(nw, mock.Mock(status_code=code, message=message)) is ready
        assert nw.ready is ready
        assert nw.connected is ready
        assert test_server.active is active
        # When to try again
        assert mock_downloader.plan_server.called is not ready

    def test_hard_reset_returns_its_articles(self, nw, connection, test_server):
        """Articles that are not given back are never downloaded, so their job would not finish"""
        nzf = mock.MagicMock()
        nzf.nzo.removed_from_queue = False
        in_flight, queued = (Article("%s@test" % name, 100, nzf) for name in ("in-flight", "queued"))
        for article in (in_flight, queued):
            assert article.get_article(test_server, [test_server])
        nw.read()
        nw.decoder.expect(in_flight)
        nw.next_request = (b"BODY <queued@test>\r\n", queued)

        nw.hard_reset(wait=False)

        for article in (in_flight, queued):
            assert article.get_article(test_server, [test_server]), article
        assert nw.nntp is None
        assert nw.next_request is None
        assert nw.connected is False
        assert nw.ready is False

    def test_instant_connect_is_watched(self, nw, test_server, mock_downloader, instant_connect):
        """A connection that is made instantly should be watched right away, not after the server timeout"""
        nw.init_connect()

        assert nw.connected is True
        assert nw in test_server.busy_threads
        assert nw not in test_server.idle_threads
        assert mock_downloader.selector.get_key(nw.nntp.fileno).data is nw
        assert nw.decoder.expected == 1

    @pytest.mark.config({"outgoing_nntp_ip": "192.0.2.1"})
    def test_instant_connect_failure_resets_once(self, nw, test_server, instant_connect):
        """A connection that fails instantly should be reset by the failure, without init_connect raising"""
        nw.init_connect()

        assert "192.0.2.1" in test_server.warning
        assert test_server.bad_cons == 1
        assert nw.generation == 1
        assert nw.nntp is None
        assert nw.connected is False
        assert nw in test_server.idle_threads
        assert nw.timeout > time.time()

    @pytest.mark.config({"outgoing_nntp_ip": "192.0.2.1"})
    def test_address_lookup_uses_outgoing_ip(self, test_server, mock_downloader):
        """The server can be reached, but not from an address that is not ours"""
        test_server.request_addrinfo_blocking()
        assert test_server.addrinfo is False


def test_one_read_per_select_event(monkeypatch):
    """Decoder.recv drains what OpenSSL holds, so nothing reads again for it"""
    nw = mock.Mock(connected=True, generation=1, timeout=None)
    nw.read.return_value = 100
    downloader = mock.Mock(force_disconnect=False, shutdown=False, sleep_time=0, bandwidth_limit=0)
    monkeypatch.setattr(sabnzbd, "BPSMeter", mock.Mock(), raising=False)

    Downloader.process_nw_read(downloader, nw, 1)

    nw.read.assert_called_once_with(generation=1)
    sabnzbd.BPSMeter.update.assert_called_once_with(nw.server.id, 100)


class TestRequestTracking:
    """Requests in flight are counted by the decoder"""

    def test_unsolicited_response_resets_connection(self, nw, connection, test_server, mock_downloader):
        """A line the server sends to an idle connection should reset it, not stop the downloader"""
        mock_downloader.force_disconnect = False
        nw.read()
        assert nw.ready is True
        assert nw.decoder.expected == 0

        connection.sendall(b"400 Idle timeout\r\n")
        generation = nw.generation
        Downloader.process_nw_read(mock_downloader, nw, generation)

        assert nw.generation == generation + 1
        assert nw.nntp is None
        assert test_server.active is True

    def test_failed_send_is_retried(self, ready_nw):
        """A send that raises should not use up the pipelining capacity"""
        command = b"BODY <test@home>\r\n"
        ready_nw.nntp.sock.send.side_effect = [BlockingIOError(), len(command)]
        ready_nw.next_request = (command, None)

        ready_nw.write()
        assert ready_nw.next_request == (command, None)
        assert ready_nw.decoder.expected == 0

        ready_nw.write()
        assert ready_nw.next_request is None
        assert ready_nw.decoder.expected == 1

    def test_pipelining_limit(self, ready_nw, test_server, mock_downloader):
        """No more requests are sent than pipelining_requests allows"""
        test_server.pipelining_requests = 2

        for i in range(3):
            ready_nw.next_request = (b"BODY <%d@home>\r\n" % i, None)
            ready_nw.write()

        assert ready_nw.nntp.sock.send.call_count == 2
        assert ready_nw.decoder.expected == 2
        assert ready_nw.next_request is not None
        mock_downloader.modify_socket.assert_called_with(ready_nw, selectors.EVENT_READ)
