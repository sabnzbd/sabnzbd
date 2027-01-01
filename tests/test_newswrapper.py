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
import contextlib
import select
import socket
import ssl
import threading
import warnings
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
    @pytest.mark.parametrize("part_check, part, size", [(True, 7, 900), (False, None, None), (None, None, None)])
    def test_requests_carry_the_bounds(self, monkeypatch, file_size, block_size, part_check, part, size):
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
        article.nzf.part_check = None
        article.partnum = 7
        nw.next_request = (b"BODY <test@example.invalid>\r\n", article)
        monkeypatch.setattr(newswrapper.NewsWrapper, "prepare_request", mock.Mock(return_value=True))

        def article_sink(_, article):
            # Decided by another thread just before the file can be streamed to
            article.nzf.part_check = part_check
            article.nzf.yenc_size = 900

        monkeypatch.setattr(newswrapper.NewsWrapper, "article_sink", article_sink)

        nw.write()

        nw.decoder.expect.assert_called_once_with(
            article, None, block_size=block_size, max_end=file_size, part=part, size=size
        )
        assert real_decoder.pending == (article,)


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


def make_nntp(address: tuple[str, int], **server_settings) -> newswrapper.NNTP:
    """Blocking connection, as used to test a server. The host in the settings only has to match the certificate"""
    settings = {"host": address[0], "port": address[1], "timeout": 10, "ssl": True, "ssl_context": None}
    settings |= {"ssl_verify": 0, "ssl_ciphers": None, "warning": "", **server_settings}
    nw = mock.Mock(blocking=True, thrdnum=1, server=mock.Mock(**settings))
    return newswrapper.NNTP(nw, AddrInfo(*socket.getaddrinfo(*address, 0, socket.SOCK_STREAM)[0]))


@pytest.fixture(scope="module")
def certificate(tmp_path_factory) -> tuple[str, str]:
    """We need at least some certificates for the server to work"""
    cert_dir = tmp_path_factory.mktemp("certificate")
    cert_file, key_file = str(cert_dir / "test.cert"), str(cert_dir / "test.key")
    assert misc.create_https_certificates(cert_file, key_file)
    return cert_file, key_file


@pytest.fixture
def tls_server(certificate):
    """Start a server that sends TEST_DATA to one client, returns its address"""

    def serve(server_socket: socket.socket, context: ssl.SSLContext):
        # Nobody connects when the client refuses its own settings
        with server_socket, contextlib.suppress(OSError):
            server_socket.settimeout(1)
            conn, _ = server_socket.accept()
            with context.wrap_socket(conn, server_side=True) as wrapped_socket:
                wrapped_socket.write(TEST_DATA)

    def start(maximum_version: Optional[ssl.TLSVersion] = None) -> tuple[str, int]:
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.load_cert_chain(*certificate)
        context.set_ciphers("HIGH")
        if maximum_version:
            # Ignore DeprecationWarning about old SSL/TLS settings
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                context.maximum_version = maximum_version
        # Already listen here, so the client can always connect
        server_socket = socket.create_server((TEST_HOST, 0))
        threading.Thread(target=serve, args=(server_socket, context), daemon=True).start()
        return server_socket.getsockname()

    return start


@flaky
class TestNewsWrapper:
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
    def test_newswrapper(self, tls_server, server_tls, expected_client_tls, client_cipher, can_connect):
        address = tls_server(server_tls)
        if not can_connect:
            with pytest.raises(OSError):
                make_nntp(address, ssl_ciphers=client_cipher).connect()
            return

        nntp = make_nntp(address, ssl_ciphers=client_cipher)
        nntp.connect()
        assert nntp.sock.recv(len(TEST_DATA)) == TEST_DATA
        assert nntp.sock.version() == expected_client_tls
        # OpenSSL itself can already refuse what is older
        assert nntp.nw.server.ssl_context.minimum_version == ssl.TLSVersion.TLSv1_2
        if client_cipher:
            assert nntp.sock.cipher()[0] == client_cipher
        nntp.close(send_quit=False)

    @pytest.mark.parametrize(
        "ssl_verify, trusted, host, can_connect",
        [
            (0, False, "other.test", True),
            # Minimal: only the certificate has to be valid
            (1, False, TEST_HOST, False),
            (1, True, "other.test", True),
            # Medium: also the hostname
            (2, False, TEST_HOST, False),
            (2, True, "other.test", False),
            (2, True, TEST_HOST, True),
        ],
    )
    def test_certificate_verification(self, tls_server, certificate, ssl_verify, trusted, host, can_connect):
        nntp = make_nntp(tls_server(), host=host, ssl_verify=ssl_verify)
        if trusted:
            nntp.nw.server.ssl_context.load_verify_locations(certificate[0])
            # It is not the certificate of a CA
            nntp.nw.server.ssl_context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        if can_connect:
            nntp.connect()
            assert nntp.sock.recv(len(TEST_DATA)) == TEST_DATA
        else:
            with pytest.raises(ssl.SSLCertVerificationError, match="untrusted certificate"):
                nntp.connect()
        nntp.close(send_quit=False)

    def test_other_errors_do_not_blame_the_certificate(self):
        with pytest.raises(OSError, match="reset by peer") as error:
            make_nntp((TEST_HOST, 119)).error(ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"))
        assert "certificate" not in str(error.value)

    def test_strict_certificate_verification(self):
        """Our own test certificate does not meet the extra requirements"""
        for ssl_verify, strict in ((2, False), (3, True)):
            context = make_nntp((TEST_HOST, 119), ssl_verify=ssl_verify).nw.server.ssl_context
            assert context.verify_mode == ssl.CERT_REQUIRED
            assert context.check_hostname
            assert bool(context.verify_flags & ssl.VERIFY_X509_STRICT) is strict, ssl_verify

    @pytest.mark.parametrize("host, remote_ip", [(TEST_HOST, "8.8.8.8"), ("::1", "2001:4860:4860::8888")])
    def test_socket_binding_outgoing_ip(self, host, remote_ip):
        try:
            # Nothing is sent, but it does determine which local address would be used
            with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect((remote_ip, 80))
                local_ip = sock.getsockname()[0]
        except OSError:
            pytest.skip(f"No route to {remote_ip}")

        sabnzbd.cfg.outgoing_nntp_ip.set(local_ip)
        nntp = make_nntp((host, misc.find_free_port(host, 10000)))
        # Nothing listens there, but the socket is already bound
        with pytest.raises(OSError):
            nntp.connect()
        assert nntp.sock.getsockname()[0] == local_ip
        nntp.close(send_quit=False)
