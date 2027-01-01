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
tests.test_panic - Test how startup failures are reported
"""

from pathlib import Path
from unittest import mock
from urllib.parse import urlparse
from urllib.request import url2pathname

import pytest

import sabnzbd
import sabnzbd.cfg as cfg
import sabnzbd.panic as panic
from sabnzbd.nzbqueue import NzbQueue

PANICS = [
    (panic.panic_port, ("localhost", 8080), "localhost:8081"),
    (panic.panic_port_permission, ("localhost", 80), "localhost:8080"),
    (panic.panic_host, ("bad.host", 8080), "bad.host"),
    (panic.panic_queue, ("queue.sab",), "--clean"),
    (panic.panic_tmpl, ("interface_dir",), "interface_dir"),
    (panic.panic, ("reason", "remedy"), "remedy"),
]


@pytest.fixture
def ui(monkeypatch):
    """Capture the dialog and the browser, starting from a normal desktop start"""
    ui = mock.Mock()
    ui.open.return_value = True
    monkeypatch.setattr(panic.ctypes, "windll", ui.windll, raising=False)
    monkeypatch.setattr(panic.webbrowser, "open", ui.open)
    monkeypatch.setattr(sabnzbd, "MY_FULLNAME", "SABnzbd")
    monkeypatch.setattr(sabnzbd, "WINDOWS", False)
    monkeypatch.setattr(sabnzbd, "MACOS", False)
    monkeypatch.setattr(sabnzbd, "DAEMON", False)
    monkeypatch.setattr(sabnzbd, "WIN_SERVICE", None)
    ui.dialog = ui.windll.user32.MessageBoxW
    return ui


@pytest.mark.parametrize("func, args, expected", PANICS)
class TestPanic:
    def test_windows_dialog_only(self, ui, monkeypatch, capsys, func, args, expected):
        monkeypatch.setattr(sabnzbd, "WINDOWS", True)
        func(*args)
        ui.dialog.assert_called_once()
        assert expected in ui.dialog.call_args.args[1]
        assert expected in capsys.readouterr().out
        ui.open.assert_not_called()

    @pytest.mark.parametrize("daemon", [True, False])
    def test_service_event_log_only(self, ui, monkeypatch, func, args, expected, daemon):
        monkeypatch.setattr(sabnzbd, "WINDOWS", True)
        monkeypatch.setattr(sabnzbd, "DAEMON", daemon)
        monkeypatch.setattr(sabnzbd, "WIN_SERVICE", mock.Mock())
        func(*args)
        sabnzbd.WIN_SERVICE.ErrLogger.assert_called_once()
        assert expected in sabnzbd.WIN_SERVICE.ErrLogger.call_args.args[1]
        ui.dialog.assert_not_called()
        ui.open.assert_not_called()

    def test_daemon_console_only(self, ui, monkeypatch, capsys, func, args, expected):
        monkeypatch.setattr(sabnzbd, "DAEMON", True)
        func(*args)
        assert expected in capsys.readouterr().out
        ui.open.assert_not_called()


def test_macos_alert(ui, monkeypatch):
    monkeypatch.setattr(sabnzbd, "MACOS", True)
    with mock.patch("sabnzbd.panic.subprocess.run") as run:
        panic.panic("reason")
    command = run.call_args.args[0]
    assert command[0] == "osascript"
    # As an argument, so the message can never be run as a script
    assert command[-1].strip() == "reason"
    ui.open.assert_not_called()


def test_browser_page_is_escaped(ui, monkeypatch, tmp_path):
    monkeypatch.setattr(cfg, "autobrowser", lambda: True)
    monkeypatch.setattr(panic.tempfile, "tempdir", str(tmp_path))
    panic.panic("<b>é & 100%</b>")
    page = Path(url2pathname(urlparse(ui.open.call_args.args[0]).path)).read_text(encoding="utf-8")
    assert "&lt;b&gt;é &amp; 100%&lt;/b&gt;" in page


def test_no_browser_page_without_autobrowser(ui, monkeypatch):
    monkeypatch.setattr(cfg, "autobrowser", lambda: False)
    panic.panic("reason")
    ui.open.assert_not_called()


def test_launch_a_browser(ui):
    for enable_https, https_port, url, expected in (
        (False, "", "http://localhost:8080/sabnzbd/", "http://127.0.0.1:8080/sabnzbd/"),
        (False, "", "http://::1:8080/", "http://[::1]:8080/"),
        # HTTP is only available next to HTTPS if they have their own port
        (True, "", "http://localhost:8080/", "https://127.0.0.1:8080/"),
        (True, "9090", "http://localhost:8080/", "http://127.0.0.1:8080/"),
    ):
        cfg.enable_https.set(enable_https)
        cfg.https_port.set(https_port)
        panic.launch_a_browser(url, force=True)
        assert ui.open.call_args.args[0] == expected, url


def test_unprintable_message_is_still_shown(ui, monkeypatch):
    monkeypatch.setattr(sabnzbd, "WINDOWS", True)
    monkeypatch.setattr("builtins.print", mock.Mock(side_effect=UnicodeEncodeError("ascii", "é", 0, 1, "")))
    panic.panic("é")
    ui.dialog.assert_called_once()


def test_incompatible_queue_always_exits(monkeypatch):
    """Also when the error cannot be reported"""
    monkeypatch.setattr("sabnzbd.filesystem.load_admin", lambda *_: (-1, [], []))
    monkeypatch.setattr("sabnzbd.nzbqueue.panic_queue", mock.Mock(side_effect=OSError))
    monkeypatch.setattr("sabnzbd.nzbqueue.exit_sab", mock.Mock(side_effect=SystemExit))
    with pytest.raises(SystemExit):
        NzbQueue().read_queue(0)
