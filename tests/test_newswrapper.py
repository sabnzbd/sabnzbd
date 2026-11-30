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
tests.test_newswrapper - Tests of various functions in newswrapper
"""

import errno
import ipaddress
import logging
import os
import os.path
import select
import socket
import ssl
import sys
import tempfile
import threading
import time
import warnings
from enum import Enum
from functools import cached_property
from io import BytesIO
from typing import Optional
from unittest import mock

import pytest
import sabctools
from flaky import flaky

import sabnzbd
from sabnzbd import decoder, misc, newswrapper
from sabnzbd.get_addrinfo import AddrInfo

TEST_HOST = "127.0.0.1"
TEST_HOST_IPV6 = "::1"
TEST_PORT = misc.find_free_port(TEST_HOST, 10000)
TEST_DATA = b"connection_test"


@pytest.fixture
def precheck_connection(monkeypatch):
    server = mock.Mock(active=False, ssl=False, timeout=10, have_stat=True, have_body=True)
    # Blocking, so the mock socket is read with recv_into
    nw = newswrapper.NewsWrapper(server, 0, block=True)
    nw.ready = True
    nw.decoder = sabctools.Decoder(4096)
    nw.nntp = mock.Mock(write_buffer=b"")

    article = mock.Mock(article="test@example.invalid", tries=0, decoded=False, on_disk=False)
    article.nzf.nzo.precheck = True
    article.nzf.nzo.removed_from_queue = False

    downloader = mock.Mock()
    downloader.decode.side_effect = decoder.decode
    queue = mock.Mock()
    cache = mock.Mock()
    monkeypatch.setattr(sabnzbd, "Downloader", downloader, raising=False)
    monkeypatch.setattr(sabnzbd, "NzbQueue", queue, raising=False)
    monkeypatch.setattr(sabnzbd, "ArticleCache", cache, raising=False)
    monkeypatch.setattr(decoder, "search_new_server", mock.Mock(return_value=False))

    def receive(data):
        stream = BytesIO(data)
        nw.nntp.sock.recv_into.side_effect = lambda buffer, nbytes=0: stream.readinto(buffer)
        nw.read()

    return nw, article, downloader, queue, cache, receive


class TestPrecheckResponses:
    @pytest.mark.parametrize(
        "article_id, headers, expected_success",
        [
            ("test@example.invalid", b"Message-ID: <test@example.invalid>\r\nSubject: Test\r\n", True),
            ("test@example.invalid", b"Subject: Missing message ID\r\n", False),
            ("test@example.invalid", b"Message-ID: <test@example.invalid>\r\nSubject: Removed by DMCA\r\n", False),
            ("test@example.invalid", b"Subject: Removed by DMCA\r\nMessage-ID: <test@example.invalid>\r\n", False),
            ("blocked@example.invalid", b"Message-ID: <blocked@example.invalid>\r\nSubject: Test\r\n", True),
            ("removed@example.invalid", b"Message-ID: <removed@example.invalid>\r\nSubject: Test\r\n", True),
            ("cancel@example.invalid", b"Message-ID: <cancel@example.invalid>\r\nSubject: Test\r\n", True),
            ("dmca@example.invalid", b"Message-ID: <dmca@example.invalid>\r\nSubject: Test\r\n", True),
            ("test@blocked.example.invalid", b"Message-ID: <test@blocked.example.invalid>\r\n", True),
            ("dmca@example.invalid", b"mEsSaGe-Id:\t<dmca@example.invalid>\r\nSubject: Test\r\n", True),
            ("dmca@example.invalid", b"Message-ID: <dmca@example.invalid>\r\nSubject: Removed by DMCA\r\n", False),
            ("test@example.invalid", b"Message-ID: <test@example.invalid> (Removed by DMCA)\r\n", False),
            ("blocked@example.invalid", b"Message-ID: <blocked@example.invalid> (Removed by DMCA)\r\n", False),
            ("test@example.invalid", b"Message-ID: <test@example.invalid> (<removed>)\r\n", False),
            ("test@example.invalid", b"Message-ID: (Removed by DMCA) <test@example.invalid>\r\n", False),
            ("test@example.invalid", b"Message-ID: Removed by DMCA\r\n", False),
            ("test@example.invalid", b"Message-ID: <test@example.invalid (Removed by DMCA)\r\n", False),
            ("test@example.invalid", b"Message-ID: (<removed>) <test@example.invalid>\r\n", False),
            ("dmca@example.invalid", b"Message-ID: <dmca@example.invalid> (metadata)\r\n", True),
            ("dmca@example.invalid", b"Message-ID: <dmca@example.invalid>\r\n\t(Removed by DMCA)\r\n", False),
            # RFC 3977 Appendix A.2 permits the header ID to differ from the protocol ID.
            ("45223423@example.com", b"Message-ID: <1234@example.net>\r\nSubject: Test\r\n", True),
        ],
    )
    def test_head_fallback(self, precheck_connection, article_id, headers, expected_success):
        nw, article, downloader, queue, cache, receive = precheck_connection
        article.article = article_id

        nw.queue_article(article)
        assert nw.next_request == (f"STAT <{article_id}>\r\n".encode(), article)
        nw.next_request = None
        nw.decoder.expect(article)
        receive(b"500 Command not recognized\r\n")
        assert nw.server.have_stat is False
        article.allow_new_fetcher.assert_called_once_with()
        downloader.decode.assert_not_called()

        nw.queue_article(article)
        assert nw.next_request == (f"HEAD <{article_id}>\r\n".encode(), article)
        nw.next_request = None
        nw.decoder.expect(article)
        receive(f"221 0 <{article_id}> headers follow\r\n".encode() + headers)
        queue.register_article.assert_not_called()
        receive(b".\r\n")

        downloader.reset_nw.assert_not_called()
        downloader.decode.assert_called_once()
        queue.register_article.assert_called_once_with(article, expected_success)
        article.nzf.nzo.update_download_stats.assert_not_called()
        cache.save_article.assert_not_called()
        assert article.decoded is False
        assert article.on_disk is False
        assert nw.decoder.expected == 0

    def test_stat_success(self, precheck_connection):
        nw, article, downloader, queue, cache, receive = precheck_connection
        nw.decoder.expect(article)
        receive(b"223 0 <test@example.invalid> article exists\r\n")

        downloader.reset_nw.assert_not_called()
        queue.register_article.assert_called_once_with(article, True)
        article.nzf.nzo.update_download_stats.assert_not_called()
        cache.save_article.assert_not_called()

    def test_head_response_during_download(self, precheck_connection):
        nw, article, downloader, queue, _, receive = precheck_connection
        article.nzf.nzo.precheck = False
        nw.decoder.expect(article)
        receive(b"221 0 <test@example.invalid> headers follow\r\nMessage-ID: <test@example.invalid>\r\n.\r\n")

        downloader.reset_nw.assert_called_once()
        downloader.decode.assert_not_called()
        queue.register_article.assert_not_called()

    def test_removal_scan_during_download(self, precheck_connection, monkeypatch):
        _, article, _, queue, _, _ = precheck_connection
        article.nzf.nzo.precheck = False
        monkeypatch.setattr(decoder, "decode_yenc", mock.Mock(side_effect=decoder.BadYenc))
        response = mock.Mock(status_code=222, lines=["Message-ID: <blocked@example.invalid>"])

        decoder.decode(article, response)

        queue.register_article.assert_called_once_with(article, False)


class TestRequestBounds:
    @pytest.mark.parametrize("file_size", [1000, None])
    @pytest.mark.parametrize("block_size", [16384, 0])
    def test_requests_carry_the_file_size_and_block_size(self, monkeypatch, file_size, block_size):
        server = mock.Mock(pipelining_requests=1)
        nw = newswrapper.NewsWrapper(server, 0)
        nw.nntp = mock.Mock(write_buffer=b"")
        nw.nntp.sock.send.side_effect = len
        # A real Decoder underneath, so sabctools itself checks the arguments
        real_decoder = sabctools.Decoder(4096)
        nw.decoder = mock.Mock(wraps=real_decoder, expected=0)
        article = mock.Mock()
        article.nzf.nzo.removed_from_queue = False
        article.nzf.nzo.par2_block_size.return_value = block_size
        # None while the file's size is unknown, passed on as is
        article.nzf.file_size = file_size
        nw.next_request = (b"BODY <test@example.invalid>\r\n", article)
        monkeypatch.setattr(newswrapper.NewsWrapper, "prepare_request", mock.Mock(return_value=True))
        monkeypatch.setattr(newswrapper.NewsWrapper, "article_sink", mock.Mock(return_value=None))

        nw.write()

        nw.decoder.expect.assert_called_once_with(article, None, block_size=block_size, max_end=file_size)
        assert real_decoder.pending == (article,)

    def test_an_article_held_in_memory_leaves_its_file_without_a_path(self, monkeypatch):
        server = mock.Mock(pipelining_requests=1)
        nw = newswrapper.NewsWrapper(server, 0)
        nw.nntp = mock.Mock(write_buffer=b"")
        nw.nntp.sock.send.side_effect = len
        nw.decoder = mock.Mock(expected=0)
        article = mock.Mock()
        article.nzf.nzo.removed_from_queue = False
        article.nzf.nzo.precheck = False
        nw.next_request = (b"BODY <test@example.invalid>\r\n", article)
        monkeypatch.setattr(newswrapper.NewsWrapper, "prepare_request", mock.Mock(return_value=True))
        monkeypatch.setattr(newswrapper.NewsWrapper, "article_sink", mock.Mock(return_value=None))

        nw.write()

        article.nzf.prepare_filepath.assert_not_called()


class TestReadPath:
    @pytest.mark.skipif(not sabctools.openssl_linked, reason="Decoder.recv needs the linked OpenSSL")
    def test_a_non_blocking_socket_is_read_by_the_decoder(self, precheck_connection):
        nw, article, _, queue, _, _ = precheck_connection
        nw.blocking = False

        class NoRecvInto(socket.socket):
            def recv_into(self, *args, **kwargs):
                raise AssertionError("read with recv_into instead of Decoder.recv")

        reader, writer = socket.socketpair()
        sock = NoRecvInto(fileno=reader.detach())
        sock.setblocking(False)
        nw.nntp.sock = sock
        try:
            nw.decoder.expect(article)
            writer.sendall(b"223 0 <test@example.invalid> article exists\r\n")
            select.select([sock], [], [], 5)
            nw.read()
        finally:
            sock.close()
            writer.close()

        queue.register_article.assert_called_once_with(article, True)

    def test_the_fallback_reads_what_openssl_still_holds(self, precheck_connection):
        """select() would not report decrypted bytes OpenSSL kept back, so the same read takes them"""
        nw, article, _, queue, _, _ = precheck_connection
        nw.server.ssl = True
        response = b"223 0 <test@example.invalid> article exists\r\n"
        chunks = [response[:-2], response[-2:]]

        def recv_into(buffer, nbytes=0):
            chunk = chunks.pop(0)
            with memoryview(buffer) as view:
                view[: len(chunk)] = chunk
            return len(chunk)

        nw.nntp.sock.recv_into.side_effect = recv_into
        nw.nntp.sock.pending.side_effect = lambda: len(chunks[0]) if chunks else 0
        nw.decoder.expect(article)
        nw.read()

        queue.register_article.assert_called_once_with(article, True)
        assert nw.nntp.sock.recv_into.call_args.kwargs == {"nbytes": 2}


class IPProtocolVersion(Enum):
    IPV4 = 4
    IPV6 = 6


def socket_test_server(ssl_context: ssl.SSLContext):
    """Support function that starts a mini-server"""
    # Allow reuse of the address, because our CI is too fast for the socket closing
    server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        server_socket.bind((TEST_HOST, TEST_PORT))
        server_socket.listen(1)
        server_socket.settimeout(1.0)
        conn, _ = server_socket.accept()
        with ssl_context.wrap_socket(sock=conn, server_side=True) as wrapped_socket:
            wrapped_socket.write(TEST_DATA)
    except Exception as e:
        # Skip SSL errors
        logging.info("Error in server: %s", e)
        pass
    finally:
        # Make sure to close the socket
        server_socket.close()


def get_local_ip(protocol_version: IPProtocolVersion) -> Optional[str]:
    """
    Find the ip address that would be used to send traffic towards internet. Uses the UDP Socket trick: connect is not
    sending any traffic but already prefills what would be the sender ip address.
    """
    s: Optional[socket.socket] = None
    address_to_connect_to: Optional[tuple[str, int]] = None
    if protocol_version == IPProtocolVersion.IPV4:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # Google DNS IPv4
        address_to_connect_to = ("8.8.8.8", 80)
    elif protocol_version == IPProtocolVersion.IPV6:
        s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        # Google DNS IPv6
        address_to_connect_to = ("2001:4860:4860::8888", 80)
    else:
        raise ValueError(f"Unknown protocol version: {protocol_version}")

    assert s is not None, "Socket has not been assigned!"
    assert address_to_connect_to is not None, "Address to connect to has not been assigned!"

    try:
        s.connect(address_to_connect_to)
        local_ip = s.getsockname()[0]
    except OSError as e:
        # If the network is unreachable, it's probably that we don't have an IP for this Protocol
        # On Linux, we would get ENETUNREACH where on Mac OS we would get EHOSTUNREACH
        if e.errno == errno.ENETUNREACH or e.errno == errno.EHOSTUNREACH:
            return None
        else:
            raise
    finally:
        s.close()
    return local_ip


@flaky
class TestNewsWrapper:
    @cached_property
    def cert_file(self):
        return os.path.join(tempfile.mkdtemp(), "test.cert")

    @cached_property
    def key_file(self):
        return os.path.join(tempfile.mkdtemp(), "test.key")

    @pytest.mark.parametrize(
        "server_tls, expected_client_tls, client_cipher, can_connect",
        [
            (None, "TLSv1.3", None, True),  # Default, highest
            (ssl.TLSVersion.TLSv1_2, "TLSv1.2", None, True),  # Server with just TLSv1.2
            pytest.param(
                ssl.TLSVersion.SSLv3,
                None,
                None,
                False,
                marks=pytest.mark.skipif(not ssl.HAS_SSLv3, reason="No SSLv3 in OpenSSL 4.x"),
            ),  # No connection for old TLS/SSL
            (ssl.TLSVersion.TLSv1, None, None, False),
            (ssl.TLSVersion.TLSv1_1, None, None, False),
            (None, None, "RC4-MD5", False),  # No connection for old cipher
            (None, "TLSv1.2", "AES256-SHA", True),  # Forced to TLSv1.2 if ciphers set
            pytest.param(
                None,
                None,
                "TLS_AES_128_CCM_SHA256",
                False,
                marks=pytest.mark.skipif(
                    hasattr(ssl.SSLContext, "set_ciphersuites"), reason="TLSv1.3 suites supported"
                ),
                id="tls13-suite-unsupported",
            ),  # Cannot force use of TLSv1.3 cipher before Python 3.15
            pytest.param(
                None,
                "TLSv1.3",
                "TLS_AES_128_GCM_SHA256",
                True,
                marks=pytest.mark.skipif(
                    not hasattr(ssl.SSLContext, "set_ciphersuites"), reason="Needs ssl.SSLContext.set_ciphersuites"
                ),
                id="tls13-suite",
            ),
        ],
    )
    def test_newswrapper(
        self,
        server_tls: Optional[ssl.TLSVersion],
        expected_client_tls: Optional[str],
        client_cipher: Optional[str],
        can_connect: bool,
    ):
        # We need at least some certificates for the server to work
        if not os.path.exists(self.cert_file) or not os.path.exists(self.key_file):
            misc.create_https_certificates(self.cert_file, self.key_file)

        # Create the server context
        server_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        server_context.load_cert_chain(self.cert_file, self.key_file)
        server_context.set_ciphers("HIGH")

        # Set the options
        if server_tls:
            # Ignore DeprecationWarning about old SSL/TLS settings
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                server_context.maximum_version = server_tls

        server_thread = threading.Thread(target=socket_test_server, args=(server_context,), daemon=True)
        server_thread.start()

        # Create the NNTP, mocking the required values
        # We disable certificate validation, as we use self-signed certificates
        nw = mock.Mock()
        nw.blocking = True
        nw.thrdnum = 1
        nw.server = mock.Mock()
        nw.server.host = TEST_HOST
        nw.server.port = TEST_PORT
        nw.server.info = AddrInfo(*socket.getaddrinfo(TEST_HOST, TEST_PORT, 0, socket.SOCK_STREAM)[0])
        nw.server.timeout = 10
        nw.server.ssl = True
        nw.server.ssl_context = None
        nw.server.ssl_verify = 0
        nw.server.ssl_ciphers = client_cipher

        # Do we expect failure to connect?
        if not can_connect:
            with pytest.raises(OSError):
                newswrapper.NNTP(nw, nw.server.info)
        else:
            nntp = newswrapper.NNTP(nw, nw.server.info)
            assert nntp.sock.recv(len(TEST_DATA)) == TEST_DATA

            # Assert SSL data
            assert nntp.sock.version() == expected_client_tls

            if client_cipher:
                assert nntp.sock.cipher()[0] == client_cipher

        # Wait for server to close
        server_thread.join(timeout=1.5)
        if server_thread.is_alive():
            raise RuntimeError("Test server was not stopped")
        time.sleep(1.0)

    @pytest.mark.parametrize(
        "test_host, local_ip, ip_protocol",
        [
            pytest.param(
                TEST_HOST,
                get_local_ip(protocol_version=IPProtocolVersion.IPV4),
                IPProtocolVersion.IPV4,
                id="ipv4",
            ),
            pytest.param(
                TEST_HOST_IPV6,
                get_local_ip(protocol_version=IPProtocolVersion.IPV6),
                IPProtocolVersion.IPV6,
                id="ipv6",
            ),
            (TEST_HOST, "", None),
            (TEST_HOST_IPV6, "", None),
        ],
    )
    def test_socket_binding_outgoing_ip(
        self, test_host: str, local_ip: Optional[str], ip_protocol: Optional[IPProtocolVersion], monkeypatch
    ):
        """Test to make sure that the binding of outgoing interface works as expected."""
        if local_ip is None and ip_protocol is not None:
            pytest.skip(f"No available ip for this protocol: {ip_protocol}")
        elif ip_protocol is not None:
            # We want to make sure the local ip is matching the version of the expected IP Protocol
            assert ipaddress.ip_address(local_ip).version == ip_protocol.value

        nw = mock.Mock()

        nw.blocking = True
        nw.thrdnum = 1
        nw.server = mock.Mock()
        nw.server.host = test_host
        nw.server.port = TEST_PORT
        nw.server.info = AddrInfo(*socket.getaddrinfo(test_host, TEST_PORT, 0, socket.SOCK_STREAM)[0])
        nw.server.timeout = 10
        nw.server.ssl = True
        nw.server.ssl_context = None
        nw.server.ssl_verify = 0
        nw.server.ssl_ciphers = None

        sabnzbd.cfg.outgoing_nntp_ip.set(local_ip)

        # We mock the connect as it's being called in the Init, we want to have a "functional" newswrapper.NNTP instance
        def mock_connect(self):
            pass

        with monkeypatch.context() as m:
            m.setattr("sabnzbd.newswrapper.NNTP.connect", mock_connect)
            nntp = newswrapper.NNTP(nw, nw.server.info)

        # The connection has crashed but the socket should have been bound to the provided ip in the configuration
        with pytest.raises(OSError) as excinfo:
            nntp.connect()

        if sys.platform == "win32":
            # On Windows, the error code for this is WSAECONNREFUSED (10061)
            assert excinfo.value.errno == errno.WSAECONNREFUSED
        else:
            # On Linux and macOS, the error code is ECONNREFUSED
            assert excinfo.value.errno == errno.ECONNREFUSED

        current_ip = nntp.sock.getsockname()[0]
        if local_ip != "":
            assert current_ip == local_ip
        else:
            assert current_ip is not None
        nntp.close(send_quit=False)
