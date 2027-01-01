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
from urllib.parse import unquote_plus

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pytest_httpserver import HTTPServer

from sabnzbd.notifier import send_notification, send_apprise, send_nscript, NOTIFICATION_TYPES
import sabnzbd.cfg as cfg
from sabnzbd.config import get_config


def test_missing_notification_script():
    result = send_nscript("title", "body", "other", force=True, test={"nscript_script": "missing.py"})
    assert result == 'Notification script "missing.py" does not exist'


class TestNotifier:
    URLS = "json://localhost, xml://localhost, pbul://credentials"

    @pytest.fixture(autouse=True)
    def setup_apprise(self, mocker):
        self.add = mocker.patch("apprise.Apprise.add", return_value=True)
        self.notify = mocker.patch("apprise.Apprise.notify", return_value=True)
        cfg.apprise_enable.set(True)
        cfg.apprise_urls.set(self.URLS)

    def assert_sent(self, urls: str | None, notification_type: str, **kwargs):
        """Send it and check to which URLs it went, None if it should not be sent"""
        self.add.reset_mock()
        self.notify.reset_mock()
        assert send_apprise("title", "body", notification_type, **kwargs) == ""
        assert self.notify.call_count == (urls is not None)
        assert [call.args for call in self.add.call_args_list] == ([(urls,)] if urls else [])

    def test_targets(self):
        # Only some types are enabled by default
        self.assert_sent(None, "startup")
        self.assert_sent(self.URLS, "complete")
        self.assert_sent(None, "garbage_type")

        for notification_type in NOTIFICATION_TYPES:
            get_config("apprise", f"apprise_target_{notification_type}_enable").set(True)
            self.assert_sent(self.URLS, notification_type)

        # The URLs of the type are used instead of the general ones, which are optional
        cfg.apprise_target_other.set("xml://custom/other")
        self.assert_sent("xml://custom/other", "other")
        cfg.apprise_urls.set("")
        self.assert_sent("xml://custom/other", "other")
        self.assert_sent(None, "startup")

        # Test button, with settings that are not saved yet
        self.assert_sent("json://test", "other", test={"apprise_urls": "json://test"})

    def test_notify_type(self):
        """Services use it for the icon or color"""
        for notification_type, notify_type in (
            ("complete", "success"),
            ("failed", "failure"),
            ("disk_full", "warning"),
            ("other", "info"),
        ):
            send_apprise("title", "body", notification_type, test={"apprise_urls": self.URLS})
            assert self.notify.call_args.kwargs["notify_type"] == notify_type, notification_type

    def test_failure(self):
        self.notify.return_value = False
        assert send_apprise("title", "body", "other") == "Failed to send one or more Apprise Notifications"
        self.notify.side_effect = AttributeError
        assert send_apprise("title", "body", "other") == "Failed to send Apprise message"

    def test_send_notification(self, mocker):
        # Without really starting a thread
        mocker.patch("threading.Thread.start", threading.Thread.run)
        send = mocker.patch("sabnzbd.notifier.send_apprise")
        cfg.apprise_cats.set(["tv"])
        for enabled, notification_type, category, is_sent in (
            (True, "complete", "tv", True),
            (True, "complete", None, True),
            (True, "complete", "movies", False),
            (True, "startup", "tv", False),
            (False, "complete", "tv", False),
        ):
            cfg.apprise_enable.set(enabled)
            send.reset_mock()
            send_notification("title", "body", notification_type, category)
            expected = [mocker.call("title", "body", notification_type)] if is_sent else []
            assert send.call_args_list == expected, (enabled, notification_type, category)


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
