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
from sabnzbd.get_addrinfo import AddrInfo
from tests.testhelper import wait_for


class FakeNNTPServer:
    """Minimal NNTP server for testing connection state machine"""

    def __init__(self, host: str = "127.0.0.1", port: int = 0):
        self.host: str = host
        self.port: int = port
        self.server_socket = None
        self.connections = []
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self.server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server_socket.bind((self.host, self.port))
        self.port = self.server_socket.getsockname()[1]  # Get assigned port
        self.server_socket.listen(5)
        # Closing the socket does not interrupt accept() on Linux and macOS
        self.server_socket.settimeout(0.05)
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                conn, _addr = self.server_socket.accept()
                self.connections.append(conn)
                threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()
            except OSError:
                pass

    def _handle_client(self, conn):
        try:
            conn.sendall(b"200 Welcome\r\n")
            # Keep connection alive until stop
            while not self._stop.is_set():
                conn.settimeout(0.5)
                try:
                    data = conn.recv(1024)
                    if not data:
                        break
                    if data.startswith(b"QUIT"):
                        conn.sendall(b"205 Goodbye\r\n")
                        break
                    # Simple auth responses
                    if data.startswith(b"authinfo user"):
                        conn.sendall(b"381 More auth required\r\n")
                    elif data.startswith(b"authinfo pass"):
                        conn.sendall(b"281 Auth accepted\r\n")
                except TimeoutError:
                    continue
        except Exception:
            pass
        finally:
            conn.close()

    def stop(self):
        self._stop.set()
        for conn in self.connections:
            try:
                conn.close()
            except Exception:
                pass
        if self.server_socket:
            self.server_socket.close()
        if self._thread:
            self._thread.join(timeout=2)


@pytest.fixture
def fake_nntp_server(request):
    """Fixture that provides a fake NNTP server"""
    server = FakeNNTPServer()
    server.start()
    yield server
    server.stop()


@pytest.fixture
def mock_downloader(mocker):
    """Create a minimal mock Downloader for testing"""
    import selectors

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
def test_server(request, fake_nntp_server):
    """Create a Server pointing to the fake NNTP server"""
    addrinfo = AddrInfo(
        *socket.getaddrinfo(fake_nntp_server.host, fake_nntp_server.port, socket.AF_INET, socket.SOCK_STREAM)[0]
    )

    params = getattr(request, "param", {})

    server = Server(
        server_id="test_server",
        displayname="Test Server",
        host=fake_nntp_server.host,
        port=fake_nntp_server.port,
        timeout=params.get("timeout", 5),
        threads=0,  # Don't auto-create connections
        priority=0,
        use_ssl=False,
        ssl_verify=0,
        ssl_ciphers="",
        pipelining_requests=1,
    )
    server.addrinfo = addrinfo
    return server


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

    def test_socket_connected_set_after_successful_connect_no_auth(self, test_server, mock_downloader):
        """socket_connected should be True after NNTP.connect succeeds"""
        nw = NewsWrapper(test_server, thrdnum=1)
        test_server.idle_threads.add(nw)

        nw.init_connect()

        # Wait for async connect to complete
        for _ in range(50):
            if nw.connected:
                break
            time.sleep(0.1)

        assert nw.connected is True
        assert nw.ready is False
        assert nw.nntp is not None

        # Read the 200 Welcome
        nw.nntp.sock.setblocking(True)
        nw.blocking = True
        nw.nntp.sock.settimeout(2)

        try:
            nw.read()
        except Exception:
            pass

        # Server has no user/pass so finish_connect_nw goes directly to connected state
        assert nw.connected is True
        assert nw.ready is True
        assert nw.nntp is not None

    def test_socket_connected_enables_auth_flow(self, test_server, mock_downloader):
        """connected should be True after auth completes"""
        nw = NewsWrapper(test_server, thrdnum=1)
        test_server.idle_threads.add(nw)
        test_server.username = "user"
        test_server.password = "pass"

        nw.init_connect()

        # Wait for socket_connected
        for _ in range(50):
            if nw.connected:
                break
            time.sleep(0.1)

        assert nw.connected is True
        assert nw.ready is False
        assert nw.user_sent is False

        # Read the 200 Welcome
        nw.nntp.sock.setblocking(True)
        nw.blocking = True
        nw.nntp.sock.settimeout(2)

        try:
            nw.read()
        except Exception:
            pass

        # Auth should have started
        assert nw.user_sent is True
        assert nw.next_request is not None  # Auth command queued

    def test_hard_reset_clears_all_state(self, test_server, mock_downloader):
        """hard_reset should clear nntp, socket_connected, and connected"""
        nw = NewsWrapper(test_server, thrdnum=1)
        test_server.idle_threads.add(nw)

        nw.init_connect()

        # Wait for connection
        for _ in range(50):
            if nw.connected:
                break
            time.sleep(0.1)

        assert nw.nntp is not None
        assert nw.connected is True

        nw.hard_reset(wait=False)

        assert nw.nntp is None
        assert nw.connected is False
        assert nw.ready is False

    def test_instant_connect_is_watched(self, test_server, mock_downloader, instant_connect):
        """A connection that is made instantly should be watched right away, not after the server timeout"""
        nw = NewsWrapper(test_server, thrdnum=1)
        test_server.idle_threads.add(nw)

        nw.init_connect()

        assert nw.connected is True
        assert nw in test_server.busy_threads
        assert nw not in test_server.idle_threads
        assert mock_downloader.selector.get_key(nw.nntp.fileno).data is nw
        assert nw.decoder.expected == 1

        nw.hard_reset(wait=False)

    @pytest.mark.config({"outgoing_nntp_ip": "192.0.2.1"})
    def test_instant_connect_failure_resets_once(self, test_server, mock_downloader, instant_connect):
        """A connection that fails instantly should be reset by the failure, without init_connect raising"""
        nw = NewsWrapper(test_server, thrdnum=1)
        test_server.idle_threads.add(nw)

        nw.init_connect()

        assert "192.0.2.1" in test_server.warning
        assert test_server.bad_cons == 1
        assert nw.generation == 1
        assert nw.nntp is None
        assert nw.connected is False
        assert nw in test_server.idle_threads
        assert nw.timeout > time.time()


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

    def test_unsolicited_response_resets_connection(self, fake_nntp_server, test_server, mock_downloader):
        """A line the server sends to an idle connection should reset it, not stop the downloader"""
        mock_downloader.force_disconnect = False
        nw = NewsWrapper(test_server, thrdnum=1)
        test_server.idle_threads.add(nw)
        nw.init_connect()
        wait_for(lambda: nw.connected)

        # Read the 200 Welcome
        nw.nntp.sock.setblocking(True)
        nw.blocking = True
        nw.nntp.sock.settimeout(2)
        nw.read()
        assert nw.ready is True
        assert nw.decoder.expected == 0

        fake_nntp_server.connections[0].sendall(b"400 Idle timeout\r\n")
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
