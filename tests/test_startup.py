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
from sabnzbd.misc import HostNotAvailableError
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


@WINDOWS_ONLY
def test_service_error_is_accepted_by_windows():
    """The invalid handle makes sure nothing is logged, but pywin32 does check the arguments first"""
    service = SABnzbd.SABnzbd
    evtlog = SABnzbd.win32evtlogutil.win32evtlog
    with (
        mock.patch.object(evtlog, "RegisterEventSource", return_value=0),
        mock.patch.object(evtlog, "ReportEvent", wraps=evtlog.ReportEvent) as report_event,
        pytest.raises(SABnzbd.win32api.error) as error,
    ):
        service.ErrLogger(service, "Panic exit", "Port é is in use")
    assert error.value.winerror == 6  # ERROR_INVALID_HANDLE
    assert "Port é is in use" in str(report_event.call_args.args)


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


@pytest.mark.config({"log_level": 1})
def test_loglevel_change_is_directly_applied():
    logger = logging.Logger("test_loglevel")
    handler = logging.NullHandler()
    targets = [logger, handler]

    SABnzbd.apply_loglevel(targets)
    assert [target.level for target in targets] == [logging.INFO, logging.INFO]

    sabnzbd.cfg.log_level.callback(lambda: SABnzbd.apply_loglevel(targets))
    for log_level, expected in ((2, logging.DEBUG), (0, logging.WARNING), (-1, logging.FATAL)):
        sabnzbd.cfg.log_level.set(log_level)
        assert [target.level for target in targets] == [expected, expected]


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


class TestGetWebhost:
    HOST_IP = "192.168.1.5"
    LOCALHOSTS = ["::1", "127.0.0.1"]

    @pytest.mark.parametrize(
        "web_host, expected_host, expected_browserhost",
        [
            ("127.0.0.1", "127.0.0.1", "127.0.0.1"),
            ("0.0.0.0", "0.0.0.0", "localhost"),
            ("::", "::", "localhost"),
            ("[::]", "::", "localhost"),
            ("::1", "::1", "::1"),
            ("[::1]", "[::1]", "[::1]"),
            ("", HOST_IP, HOST_IP),
            ("both", HOST_IP, HOST_IP),
            ("only-ipv4", "only-ipv4", "only-ipv4"),
            ("unknown", "0.0.0.0", "localhost"),
        ],
    )
    @pytest.mark.platform("win32")
    def test_hosts(self, web_host, expected_host, expected_browserhost):
        both = ["fd00::1", self.HOST_IP]
        with fake_getaddrinfo(**{"localhost": self.LOCALHOSTS, "": both, "both": both, "only-ipv4": [self.HOST_IP]}):
            host, port, browserhost, https_port = SABnzbd.get_webhost(web_host, 8080, None)
        assert (host, browserhost) == (expected_host, expected_browserhost)
        assert (port, https_port) == (8080, 0)

    @pytest.mark.parametrize(
        "platform, expected_host, expected_browserhost",
        [
            ("win32", "localhost", "localhost"),
            ("macos", "127.0.0.1", "localhost"),
            ("linux", "127.0.0.1", "127.0.0.1"),
        ],
    )
    @pytest.mark.platform()
    def test_localhost(self, platform, expected_host, expected_browserhost):
        with (
            fake_getaddrinfo(localhost=self.LOCALHOSTS),
            mock.patch("SABnzbd.ip_extract", return_value=self.LOCALHOSTS),
        ):
            host, _, browserhost, _ = SABnzbd.get_webhost("localhost", 8080, None)
        assert (host, browserhost) == (expected_host, expected_browserhost)

    def test_https_port(self):
        """HTTPS is disabled if it can't have its own port"""
        with fake_getaddrinfo():
            assert SABnzbd.get_webhost("127.0.0.1", 8080, 9090) == ("127.0.0.1", 8080, "127.0.0.1", 9090)
            assert sabnzbd.cfg.enable_https()
            assert SABnzbd.get_webhost("127.0.0.1", 9090, 9090) == ("127.0.0.1", 9090, "127.0.0.1", 9090)
        assert not sabnzbd.cfg.enable_https()


class SABnzbdExit(Exception):
    """Raised instead of really stopping the process"""


class TestSelectWebPort:
    @pytest.fixture(autouse=True)
    def mocks(self):
        with (
            mock.patch("SABnzbd.port_is_free", return_value=False) as self.port_is_free,
            mock.patch("SABnzbd.find_free_port", return_value=8085) as self.find_free_port,
            mock.patch("SABnzbd.get_from_url", return_value=None) as self.get_from_url,
            mock.patch("SABnzbd.upload_file_to_sabnzbd") as self.upload_file,
            mock.patch("SABnzbd.launch_a_browser") as self.launch_a_browser,
            mock.patch("SABnzbd.abort_and_show_error", side_effect=SABnzbdExit) as self.abort,
            mock.patch("SABnzbd.exit_sab", side_effect=SABnzbdExit) as self.exit_sab,
        ):
            yield

    @staticmethod
    def select(scheme="http", url=None, upload_nzbs=(), new_instance=False):
        return SABnzbd.select_web_port(scheme, "0.0.0.0", 8080, "localhost", url, upload_nzbs, None, new_instance)

    def test_free_port(self):
        self.port_is_free.return_value = True
        assert self.select() == 8080
        self.get_from_url.assert_not_called()
        self.find_free_port.assert_not_called()

    @pytest.mark.parametrize("scheme", ["http", "https"])
    @pytest.mark.config({"url_base": "/sabnzbd"})
    def test_port_used_by_other_program(self, scheme):
        assert self.select(scheme) == 8085
        self.get_from_url.assert_called_once_with("%s://localhost:8080/sabnzbd/api?&mode=version" % scheme)
        self.find_free_port.assert_called_once_with("0.0.0.0", 8080)

    def test_no_free_port(self):
        self.find_free_port.return_value = None
        assert self.select() == 8080

    def test_url_of_registry_is_used(self):
        assert self.select(url="http://registry:1234/api?apikey=key") == 8085
        self.get_from_url.assert_called_once_with("http://registry:1234/api?apikey=key&mode=version")

    @pytest.mark.config({"fixed_ports": True})
    def test_fixed_port(self):
        with pytest.raises(SABnzbdExit):
            self.select()
        self.abort.assert_called_once_with("localhost", 8080)
        self.find_free_port.assert_not_called()

    def test_unusable_address(self):
        for error, panic_func in (
            (PermissionError(), SABnzbd.panic_port_permission),
            (HostNotAvailableError(), SABnzbd.panic_host),
        ):
            self.port_is_free.side_effect = error
            with pytest.raises(SABnzbdExit):
                self.select()
            self.abort.assert_called_with("localhost", 8080, error, panic_func=panic_func)

    @pytest.mark.config({"url_base": "/sabnzbd"})
    def test_already_running(self):
        self.get_from_url.return_value = "5.3.0"
        with pytest.raises(SABnzbdExit):
            self.select()
        self.launch_a_browser.assert_called_once_with("http://localhost:8080/sabnzbd/", force=True)
        self.exit_sab.assert_called_once_with(0)

    def test_already_running_with_nzbs(self):
        self.get_from_url.return_value = "5.3.0"
        with pytest.raises(SABnzbdExit):
            self.select(upload_nzbs=["first.nzb", "second.nzb"])
        assert [call.args[1] for call in self.upload_file.call_args_list] == ["first.nzb", "second.nzb"]
        self.launch_a_browser.assert_not_called()
        self.exit_sab.assert_called_once_with(0)

    def test_new_instance(self):
        """Should use another port, even if SABnzbd is already running"""
        self.get_from_url.return_value = "5.3.0"
        assert self.select(new_instance=True) == 8085
        self.get_from_url.assert_not_called()


def test_evaluate_inipath(tmp_path):
    existing_file = tmp_path / "settings"
    existing_file.touch()
    (tmp_path / "backup.bak").touch()

    assert SABnzbd.evaluate_inipath(tmp_path) == str(tmp_path / "sabnzbd.ini")
    assert SABnzbd.evaluate_inipath(tmp_path / "sub" / "..") == str(tmp_path / "sabnzbd.ini")
    assert SABnzbd.evaluate_inipath(existing_file) == str(existing_file)
    assert SABnzbd.evaluate_inipath(str(tmp_path / "backup")) == str(tmp_path / "backup")
    # Only something with an extension can be a new file
    assert SABnzbd.evaluate_inipath(tmp_path / "new.ini") == str(tmp_path / "new.ini")
    assert SABnzbd.evaluate_inipath(tmp_path / "new") == str(tmp_path / "new" / "sabnzbd.ini")
    assert SABnzbd.evaluate_inipath(tmp_path / ".new") == str(tmp_path / ".new" / "sabnzbd.ini")
