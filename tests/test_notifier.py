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
tests.test_notifier - Testing notification functionality
"""

import base64
import email
import email.policy
import json
import queue
import re
import socket
import socketserver
import threading
import time
from unittest import mock, TestCase
from urllib.parse import unquote_plus

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pytest_httpserver import HTTPServer

from sabnzbd.notifier import send_notification, send_apprise, NOTIFICATION_TYPES
import sabnzbd.cfg as cfg
from sabnzbd.config import Option


class TestNotifier(TestCase):
    @mock.patch("sabnzbd.DIR_PROG")
    @mock.patch("apprise.Apprise.notify")
    @mock.patch("apprise.Apprise.add")
    def test_send_apprise_notification(self, mock_add, mock_notify, mock_sabdir):
        """
        Test send_apprise() outside of threading call to verify it handles requests properly
        """

        #
        # Mocks below pertain to testing
        #

        # Asset just needs to be anything at all
        mock_sabdir.return_value = "/tmp"
        cfg.apprise_enable.set(True)
        urls = ", ".join(
            [
                "json://localhost",
                "xml://localhost",
                "pbul://credentials",
            ]
        )
        cfg.apprise_urls.set(urls)
        mock_notify.return_value = True

        # Startup is disabled by default
        assert send_apprise("title", "body", "startup") == ""
        assert mock_notify.call_count == 0
        mock_notify.reset_mock()
        mock_add.reset_mock()

        cfg.apprise_target_startup_enable.set(True)
        assert send_apprise("title", "body", "startup") == ""
        assert mock_notify.call_count == 1
        mock_add.assert_called_once_with(urls)
        mock_notify.reset_mock()
        mock_add.reset_mock()

        for attr in dir(cfg):
            # Enable all of our apprise attributes
            if isinstance(getattr(cfg, attr), Option) and re.match("^apprise_target_.+_enable$", attr):
                getattr(cfg, attr).set(True)

        for t in NOTIFICATION_TYPES.keys():
            mock_notify.reset_mock()
            mock_add.reset_mock()
            assert send_apprise("title", "body", t) == ""
            assert mock_notify.call_count == 1
            assert mock_add.call_count == 1
            mock_add.assert_called_once_with(urls)

        # Garbage in, get's garbage out
        mock_notify.reset_mock()
        mock_add.reset_mock()
        assert send_apprise("title", "body", "garbage_type") == ""
        # Nothing sent
        assert mock_notify.call_count == 0
        assert mock_add.call_count == 0

        # No URLs defined
        cfg.apprise_urls.set("")
        mock_notify.reset_mock()
        mock_add.reset_mock()
        assert send_apprise("title", "body", "other") == ""
        assert mock_notify.call_count == 0
        assert mock_add.call_count == 0

        # Special Targets
        mock_notify.reset_mock()
        mock_add.reset_mock()
        cfg.apprise_target_other.set("xml://custom/other")
        assert send_apprise("title", "body", "other") == ""
        assert mock_notify.call_count == 1
        assert mock_add.call_count == 1
        # Target value over-rides; this tests that a user can provide
        # over-rides to the Apprise URLs
        mock_add.assert_called_once_with("xml://custom/other")

        # Over-ride is still set even if general URLS are provided
        cfg.apprise_urls.set(urls)
        mock_notify.reset_mock()
        mock_add.reset_mock()
        assert send_apprise("title", "body", "other") == ""
        assert mock_notify.call_count == 1
        assert mock_add.call_count == 1
        # Target value over-rides; this tests that a user can provide
        # over-rides to the Apprise URLs
        mock_add.assert_called_once_with("xml://custom/other")

        # Test case where notify() fails
        mock_notify.return_value = False
        mock_notify.reset_mock()
        mock_add.reset_mock()
        # A non-string is returned
        assert send_apprise("title", "body", "other") != ""
        assert mock_notify.call_count == 1
        assert mock_add.call_count == 1

        # Test other exception handlings
        mock_notify.return_value = None
        mock_notify.side_effect = AttributeError
        mock_notify.reset_mock()
        mock_add.reset_mock()
        # A non-string is returned
        assert send_apprise("title", "body", "other") != ""
        assert mock_notify.call_count == 1
        assert mock_add.call_count == 1

        # Test Mode
        # Return the status to being a proper return value
        mock_notify.return_value = True
        mock_notify.side_effect = None
        mock_notify.reset_mock()
        mock_add.reset_mock()
        # Download is enabled by default; set Test flag
        assert send_apprise("title", "body", "download", test={"apprise_urls": urls}) == ""
        assert mock_notify.call_count == 1
        assert mock_add.call_count == 1
        mock_add.assert_called_once_with(urls)

    @mock.patch("threading.Thread.start")
    def test_send_notification_as_apprise(self, mock_thread):
        """
        Test send_apprise() inside it's threaded check environment
        """

        # Set up our config the way we want it
        cfg.apprise_enable.set(True)
        cfg.apprise_urls.set("okay://")

        # startup is disabled by default
        assert not cfg.apprise_target_startup_enable.get()
        send_notification("title", "body", "startup")
        assert mock_thread.call_count == 0
        mock_thread.reset_mock()

        cfg.apprise_target_startup_enable.set(True)
        assert cfg.apprise_target_startup_enable.get()
        send_notification("title", "body", "startup")
        assert mock_thread.call_count == 1
        mock_thread.reset_mock()


class FakeMqttHandler(socketserver.StreamRequestHandler):
    """Minimal MQTT broker, stores the content of the published messages"""

    def handle(self):
        # The packets are so small that their length always fits in the second byte
        while header := self.rfile.read(2):
            packet_type = header[0] >> 4
            content = self.rfile.read(header[1])
            if packet_type == 1:
                # Accept the connection
                self.wfile.write(b"\x20\x02\x00\x00")
            elif packet_type == 3:
                self.server.received.put(content)


class FakeSmtpHandler(socketserver.StreamRequestHandler):
    """Minimal mail server, stores the content of the mails"""

    def handle(self):
        self.wfile.write(b"220 Ready\r\n")
        while command := self.rfile.readline().strip().upper():
            if command == b"DATA":
                self.wfile.write(b"354 Send the mail\r\n")
                mail = b""
                # Also stop if the connection is lost
                while (line := self.rfile.readline()) not in (b".\r\n", b""):
                    mail += line
                self.server.received.put(mail)
            self.wfile.write(b"221 Bye\r\n" if command == b"QUIT" else b"250 OK\r\n")


@pytest.fixture
def fake_server(request):
    """Run the handler given as parameter on a local port, handlers put what they receive in server.received"""
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), request.param) as server:
        server.daemon_threads = True
        server.received = queue.Queue()
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        yield server
        server.shutdown()


class TestAppriseSend:
    """Really send notifications, to a local server, so missing dependencies of Apprise are noticed.
    Uses 127.0.0.1 because localhost tries IPv6 first, which is slow on Windows."""

    @staticmethod
    def send(url: str) -> str:
        return send_apprise("SABnzbd title", "SABnzbd message", "other", test={"apprise_urls": url})

    @pytest.mark.parametrize(
        "url",
        [
            "json://{server}/",
            "xml://{server}/",
            "form://{server}/",
            "ntfy://{server}/topic",
            "gotify://{server}/Aabcdefghijklmn",
        ],
    )
    def test_send(self, httpserver: HTTPServer, url: str):
        httpserver.expect_request(re.compile(".*"), method="POST").respond_with_json({})

        assert self.send(url.format(server=f"127.0.0.1:{httpserver.port}")) == ""

        assert len(httpserver.log) == 1
        body = unquote_plus(httpserver.log[0][0].get_data(as_text=True))
        assert "SABnzbd title" in body
        assert "SABnzbd message" in body

    def test_send_oauth(self, httpserver: HTTPServer, monkeypatch):
        """Twitter is the only service that uses requests-oauthlib and oauthlib"""
        tweet_url = f"http://127.0.0.1:{httpserver.port}/tweets"
        monkeypatch.setattr("apprise.plugins.twitter.NotifyTwitter.twitter_tweet", tweet_url)
        httpserver.expect_request("/tweets", method="POST").respond_with_json({"data": {"id": "1"}}, status=201)

        assert self.send("twitter://consumer_key/consumer_secret/access_key/access_secret?mode=tweet") == ""

        assert len(httpserver.log) == 1
        request = httpserver.log[0][0]
        assert "SABnzbd message" in request.json["text"]
        assert request.headers["Authorization"].startswith("OAuth ")
        assert "oauth_signature=" in request.headers["Authorization"]

    def test_send_failure(self, httpserver: HTTPServer):
        """An error of the service should be reported to the user"""
        httpserver.expect_request("/", method="POST").respond_with_data("", status=500)

        assert self.send(f"json://127.0.0.1:{httpserver.port}/") != ""

        assert len(httpserver.log) == 1

    @pytest.mark.parametrize("fake_server", [FakeMqttHandler], indirect=True)
    def test_send_mqtt(self, fake_server, monkeypatch):
        """The only service that uses paho-mqtt"""
        # Apprise only waits 10ms for the broker to accept the connection, too short for a busy system
        monkeypatch.setattr("apprise.plugins.mqtt.sleep", lambda _: time.sleep(0.5))

        assert self.send(f"mqtt://127.0.0.1:{fake_server.server_address[1]}/sabnzbd/topic") == ""

        message = fake_server.received.get(timeout=5)
        assert b"sabnzbd/topic" in message
        assert b"SABnzbd title" in message
        assert b"SABnzbd message" in message

    def test_send_bark_encrypted(self, httpserver: HTTPServer):
        """Uses cryptography to encrypt the notification"""
        key = "0123456789abcdef"
        httpserver.expect_request("/push", method="POST").respond_with_json({})

        assert self.send(f"bark://127.0.0.1:{httpserver.port}/device?key={key}") == ""

        assert len(httpserver.log) == 1
        request = httpserver.log[0][0]
        assert "SABnzbd" not in request.get_data(as_text=True)
        ciphertext = base64.b64decode(request.json["ciphertext"])
        payload = json.loads(AESGCM(key.encode()).decrypt(request.json["iv"].encode(), ciphertext, None))
        assert payload["title"] == "SABnzbd title"
        assert payload["body"] == "SABnzbd message"

    @pytest.mark.parametrize("fake_server", [FakeSmtpHandler], indirect=True)
    def test_send_email(self, fake_server):
        server = f"127.0.0.1:{fake_server.server_address[1]}"
        assert self.send(f"mailto://{server}?from=from@example.com&to=to@example.com&mode=insecure") == ""

        message = email.message_from_bytes(fake_server.received.get(timeout=5), policy=email.policy.default)
        assert message["Subject"] == "SABnzbd title"
        assert "from@example.com" in message["From"]
        assert "to@example.com" in message["To"]
        assert "SABnzbd message" in message.get_body().get_content()

    def test_send_syslog(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
            server.bind(("127.0.0.1", 0))
            server.settimeout(5)
            assert self.send(f"rsyslog://127.0.0.1:{server.getsockname()[1]}/") == ""

            message = server.recv(4096)
            assert b"SABnzbd title" in message
            assert b"SABnzbd message" in message
