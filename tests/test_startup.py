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
tests.test_startup - Testing functions in SABnzbd.py
"""

import json
import logging
import os
import socket
import subprocess
import sys
from unittest import mock

import pytest

import sabnzbd
import SABnzbd
from sabnzbd.constants import DEF_NETWORKING_TIMEOUT
from tests.testhelper import SAB_BASE_DIR

WINDOWS_ONLY = pytest.mark.skipif(not sys.platform.startswith("win"), reason="Windows only")

SERVICE_OPTIONS = ["--username", "domain\\user", "--password", "secret", "--startup", "auto", "--interactive"]


@pytest.fixture
def command_line(monkeypatch):
    """Run the command line handler with the given arguments"""

    def _command_line(*args):
        monkeypatch.setattr(sys, "argv", ["SABnzbd.py", *args])
        return SABnzbd.commandline_handler()

    return _command_line


class TestCommandLine:
    PROGRAM = os.path.abspath("SABnzbd.py")
    INI_FILE = os.path.abspath("sab.ini")

    def test_service_options(self, command_line):
        service, sab_opts, serv_opts, upload_nzbs = command_line("-f", "sab.ini", *SERVICE_OPTIONS, "install")
        assert service == "install"
        # These are stored in the registry, so they should not have the password
        assert sab_opts == [("-f", self.INI_FILE)]
        # Only options in front of the command are used by pywin32
        assert serv_opts == [self.PROGRAM, *SERVICE_OPTIONS, "install"]
        assert upload_nzbs == []

    def test_service_option_with_empty_value(self, command_line):
        """The command should never be mistaken for the value of the option"""
        _, _, serv_opts, _ = command_line("--password", "", "update")
        assert serv_opts == [self.PROGRAM, "--password", "", "update"]

    def test_service_options_without_service(self, command_line):
        """Older versions stored the service options in the registry, so we can still be started with them"""
        service, sab_opts, _, _ = command_line("-f", "sab.ini", *SERVICE_OPTIONS, "--pause")
        assert not service
        assert sab_opts == [("-f", self.INI_FILE), ("--pause", "")]

    def test_upload_nzbs(self, command_line):
        service, sab_opts, serv_opts, upload_nzbs = command_line("-p", "first.nzb", "readme.txt", "second.nzb.gz")
        assert not service
        assert sab_opts == [("-p", "")]
        assert serv_opts == [self.PROGRAM]
        assert upload_nzbs == [os.path.abspath("first.nzb"), os.path.abspath("second.nzb.gz")]

    @WINDOWS_ONLY
    def test_service_options_reach_pywin32(self, command_line):
        with (
            mock.patch("win32serviceutil.InstallService") as install_service,
            mock.patch("SABnzbd.set_serv_parms", return_value=True) as set_serv_parms,
        ):
            command_line("-f", "sab.ini", *SERVICE_OPTIONS, "install")
            assert SABnzbd.handle_windows_service()

        settings = install_service.call_args.kwargs
        assert settings["userName"] == "domain\\user"
        assert settings["password"] == "secret"
        assert settings["startType"] == SABnzbd.win32service.SERVICE_AUTO_START
        assert settings["bRunInteractive"]
        set_serv_parms.assert_called_once_with("SABnzbd", [("-f", self.INI_FILE)])

    @WINDOWS_ONLY
    def test_service_requires_ini_file(self, command_line, capsys):
        with mock.patch("win32serviceutil.HandleCommandLine") as handle_command_line:
            command_line("install")
            assert SABnzbd.handle_windows_service()
        handle_command_line.assert_not_called()
        assert "-f <path> parameter is required" in capsys.readouterr().out


@WINDOWS_ONLY
def test_service_stop_is_reported_before_shutdown():
    calls = mock.Mock()
    with mock.patch("sabnzbd.shutdown_program", calls.shutdown_program):
        SABnzbd.SABnzbd.SvcStop(calls)
    assert [call[0] for call in calls.mock_calls] == ["ReportServiceStatus", "shutdown_program"]
    assert calls.ReportServiceStatus.call_args.args == (SABnzbd.win32service.SERVICE_STOP_PENDING,)


@pytest.fixture
def gui_logger():
    """Logger with only the GUI handler, without sending any notifications"""
    logger = logging.Logger("test_gui_logger")
    logger.gui_handler = SABnzbd.GUIHandler(3)
    logger.addHandler(logger.gui_handler)
    with mock.patch("sabnzbd.notifier.send_notification") as logger.send_notification:
        yield logger


class TestGUIHandler:
    @pytest.mark.parametrize(
        "args, expected",
        [
            (("Simple",), "Simple"),
            (("File %s of %d", "a%b", 2), "File a%b of 2"),
            # No arguments, so these are not format strings
            (("Disk is 100%",), "Disk is 100%"),
            (("Disk is 100% full",), "Disk is 100% full"),
            (("Cannot create folder /tmp/50% off",), "Cannot create folder /tmp/50% off"),
            # Not a string
            ((ValueError("Failure"),), "Failure"),
            # Wrong arguments should still show as much as possible
            (("Unexpected", "argument"), "Unexpected('argument',)"),
            (("%s and %s", "one"), "%s and %s('one',)"),
            (("Only at 100%", "argument"), "Only at 100%('argument',)"),
            ((ValueError("Failure"), "argument"), "Failure('argument',)"),
        ],
    )
    def test_message(self, gui_logger, args, expected):
        gui_logger.warning(*args)
        warning = gui_logger.gui_handler.content()[0]
        assert warning["text"] == expected
        assert warning["type"] == "WARNING"
        # Has to be suitable for the API
        assert json.loads(json.dumps(gui_logger.gui_handler.content())) == [warning]

    def test_traceback(self, gui_logger):
        try:
            raise RuntimeError("Oops")
        except RuntimeError:
            gui_logger.error("Failed", exc_info=True)
        text = gui_logger.gui_handler.content()[0]["text"]
        assert text.startswith("Failed\nTraceback")
        assert "RuntimeError: Oops" in text

    def test_only_last_warnings_are_kept(self, gui_logger):
        for number in range(5):
            gui_logger.warning("Warning %d", number)
        assert gui_logger.gui_handler.count() == 3
        assert [w["text"] for w in gui_logger.gui_handler.content()] == ["Warning 2", "Warning 3", "Warning 4"]

    def test_clear(self, gui_logger):
        gui_logger.warning("First")
        gui_logger.gui_handler.clear()
        assert gui_logger.gui_handler.count() == 0
        assert gui_logger.gui_handler.content() == []

        # The limit should still apply
        for number in range(5):
            gui_logger.warning("Warning %d", number)
        assert gui_logger.gui_handler.count() == 3

    def test_no_repeated_notifications_from_same_source(self, gui_logger):
        with mock.patch("SABnzbd.time.time", return_value=1000) as current_time:
            for _ in range(2):
                gui_logger.warning("Repeated")
                gui_logger.error("Also repeated")
            assert [call.args[1:] for call in gui_logger.send_notification.call_args_list] == [
                ("Repeated", "warning"),
                ("Also repeated", "error"),
            ]

            current_time.return_value += DEF_NETWORKING_TIMEOUT
            gui_logger.gui_handler.handle(gui_logger.makeRecord("", logging.ERROR, "source.py", 1, "New", (), None))
            gui_logger.gui_handler.handle(gui_logger.makeRecord("", logging.ERROR, "source.py", 1, "New", (), None))
            assert gui_logger.send_notification.call_count == 3


class TestRelaunch:
    ARGS = ["dir with space/show args.py", "-f", "/my data/sab.ini", 'quo"te', "", "plain", "slash at end \\"]

    @pytest.mark.parametrize("optimize, flags", [(0, []), (1, ["-O"]), (2, ["-OO"])])
    @pytest.mark.platform("linux")
    def test_from_source(self, monkeypatch, optimize, flags):
        # Restore directly afterwards, because pytest also needs the flags
        with monkeypatch.context() as patch, mock.patch("os.execv") as execv:
            patch.setattr(sys, "argv", self.ARGS)
            patch.setattr(sys, "flags", mock.Mock(optimize=optimize))
            SABnzbd.relaunch()
        execv.assert_called_once_with(sys.executable, [sys.executable, *flags, *self.ARGS])

    @pytest.mark.platform("win32")
    def test_from_windows_binary(self, monkeypatch):
        monkeypatch.setattr(
            sys, "argv", ["C:\\Program Files\\SABnzbd\\SABnzbd.exe", "-f", "C:\\my data\\sab.ini", "-p"]
        )
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        with mock.patch("os.execv") as execv:
            SABnzbd.relaunch()
        execv.assert_called_once_with(
            sys.executable, ['"C:\\Program Files\\SABnzbd\\SABnzbd.exe"', "-f", '"C:\\my data\\sab.ini"', "-p"]
        )

    def test_arguments_survive(self, tmp_path):
        """Really replace a process, to see what arrives on the other side"""
        script = tmp_path / self.ARGS[0]
        script.parent.mkdir()
        script.write_text("import json, sys; print(json.dumps(sys.argv))")
        args = [str(script), *self.ARGS[1:]]
        output = subprocess.run(
            [sys.executable, "-c", "import sys, SABnzbd; sys.argv = sys.argv[1:]; SABnzbd.relaunch()", *args],
            cwd=os.path.join(SAB_BASE_DIR, ".."),
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert json.loads(output.stdout) == args, output.stderr


def test_wake_up_during_tasks_is_not_lost(monkeypatch):
    """The main loop should not wait if it was notified while it was not waiting"""
    monkeypatch.setattr(sabnzbd, "TRIGGER_RESTART", False)
    sabnzbd.MAIN_LOOP_EVENT.clear()
    try:
        sabnzbd.trigger_restart()
        assert sabnzbd.TRIGGER_RESTART
        assert sabnzbd.MAIN_LOOP_EVENT.wait(0)
    finally:
        sabnzbd.MAIN_LOOP_EVENT.clear()


def fake_getaddrinfo(**hosts):
    """Resolve only the given hosts, always resolves numeric addresses"""

    def _getaddrinfo(host, port, *args, **kwargs):
        addresses = hosts.get(host, [host] if host.replace(".", "").isdigit() or ":" in host else [])
        if not addresses:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [
            (socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM, 0, "", (address, port))
            for address in addresses
        ]

    return mock.patch("socket.getaddrinfo", _getaddrinfo)


class TestAllLocalhosts:
    @pytest.mark.parametrize(
        "localhost, ipv6_hosting, expected",
        [
            (["127.0.0.1"], False, ["127.0.0.1"]),
            (["::1", "127.0.0.1"], False, ["127.0.0.1"]),
            (["::1", "127.0.0.1", "::1"], True, ["::1", "127.0.0.1"]),
            (["::1"], True, ["::1"]),
            # There should always be an address to listen on
            (["::1"], False, ["127.0.0.1"]),
            ([], False, ["127.0.0.1"]),
        ],
    )
    def test_all_localhosts(self, localhost, ipv6_hosting, expected):
        with (
            fake_getaddrinfo(localhost=localhost),
            mock.patch("SABnzbd.socket.socket"),
            mock.patch("sabnzbd.cfg.ipv6_hosting", return_value=ipv6_hosting),
        ):
            assert SABnzbd.all_localhosts() == expected
