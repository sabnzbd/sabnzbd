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
tests.test_scheduler - Testing functions in scheduler.py
"""

import logging
import time
from unittest import mock
from unittest.mock import call

import pytest

import sabnzbd
import sabnzbd.cfg as cfg
import sabnzbd.config as config
import sabnzbd.scheduler as scheduler
from sabnzbd.constants import HIGH_PRIORITY, LOW_PRIORITY, NORMAL_PRIORITY

DAILY = [1, 2, 3, 4, 5, 6, 7]


@pytest.fixture
def sab(monkeypatch):
    """Record every call to the parts of SABnzbd that a schedule can control"""
    sab = mock.Mock()
    for name in ("Downloader", "PostProcessor", "DirScanner", "RSSReader", "BPSMeter", "NzbQueue"):
        monkeypatch.setattr(sabnzbd, name, getattr(sab, name), raising=False)
    for module, name in (
        (sabnzbd, "shutdown_program"),
        (sabnzbd.downloader, "pause_all"),
        (sabnzbd.downloader, "unpause_all"),
        (sabnzbd.config, "create_config_backup"),
        (sabnzbd.config, "save_config"),
        (sabnzbd.api, "history_remove_failed"),
        (sabnzbd.api, "history_remove_completed"),
    ):
        monkeypatch.setattr(module, name, getattr(sab, name))
    sab.BPSMeter.get_quota.return_value = (None, 0, 0)
    sab.PostProcessor.paused = False
    return sab


def planned_tasks(*lines: str) -> list[mock._Call]:
    """The tasks that are planned for these schedules, without the ones that are always there"""
    cfg.schedules.set(list(lines))
    with mock.patch.object(scheduler.kronos, "ThreadedScheduler") as threaded_scheduler:
        scheduler.Scheduler()
    tasks = threaded_scheduler.return_value.add_daytime_task.call_args_list
    always = ("recurring_version_check", "midnight_history_purge", "midnight_bps", "check_server_expiration")
    return [task for task in tasks if task.args[1] not in always]


def set_time(monkeypatch, weekday: int, hour: int):
    """Monday is 1, just like in the schedules"""
    now = time.struct_time((2026, 6, weekday, hour, 0, 0, weekday - 1, 151 + weekday, 0))
    monkeypatch.setattr(time, "localtime", lambda *args: now)


class TestLoadSchedules:
    def test_actions(self, sab):
        """Every action does what it says at the planned time"""
        expected = {
            "resume": call.unpause_all(),
            "pause": call.Downloader.pause(),
            "pause_all": call.pause_all(),
            "shutdown": call.shutdown_program(),
            "pause_post": call.PostProcessor.pause(),
            "resume_post": call.PostProcessor.resume(),
            "speedlimit 50%": call.Downloader.limit_speed("50%"),
            "speedlimit 0": call.Downloader.limit_speed("0"),
            "scan_folder": call.DirScanner.scan(),
            "rss_scan": call.RSSReader.run(),
            "create_backup": call.create_config_backup(),
            "remove_failed": call.history_remove_failed(),
            "remove_completed": call.history_remove_completed(),
            "enable_quota": call.BPSMeter.set_status(True),
            "disable_quota": call.BPSMeter.set_status(False),
            "pause_all_low": call.NzbQueue.pause_on_prio(LOW_PRIORITY),
            "pause_all_normal": call.NzbQueue.pause_on_prio(NORMAL_PRIORITY),
            "pause_all_high": call.NzbQueue.pause_on_prio(HIGH_PRIORITY),
            "resume_all_low": call.NzbQueue.resume_on_prio(LOW_PRIORITY),
            "resume_all_normal": call.NzbQueue.resume_on_prio(NORMAL_PRIORITY),
            "resume_all_high": call.NzbQueue.resume_on_prio(HIGH_PRIORITY),
            "pause_cat tv": call.NzbQueue.pause_on_cat("tv"),
            "resume_cat My Shows": call.NzbQueue.resume_on_cat("My Shows"),
        }
        for action, result in expected.items():
            # The interface leaves a space at the end if there is no value
            for line in ("1 30 6 135 %s" % action, "1 30 6 135 %s " % action):
                (task,) = planned_tasks(line)
                function, name, days, _, time_of_day = task.args
                assert (name, days, time_of_day) == (action.split()[0], [1, 3, 5], (6, 30)), line

                sab.reset_mock()
                function(*task.kwargs["args"])
                assert sab.mock_calls == [result], line

    def test_restart(self, sab, monkeypatch):
        monkeypatch.setattr(sabnzbd, "TRIGGER_RESTART", False)
        (task,) = planned_tasks("1 30 6 1 restart")
        task.args[0](*task.kwargs["args"])
        assert sabnzbd.TRIGGER_RESTART is True

    def test_servers(self, sab):
        """The name of a server can contain spaces"""
        for name in ("server.test", "My server"):
            server = config.ConfigServer(name, {"host": "server.test", "enable": 0})
            for action, enabled in (("enable_server", 1), ("disable_server", 0)):
                (task,) = planned_tasks("1 30 6 1 %s %s" % (action, name))
                sab.reset_mock()
                task.args[0](*task.kwargs["args"])
                assert server.enable() == enabled, (name, action)
                sab.Downloader.update_server.assert_called_once_with(name)

    def test_days(self, sab):
        """Anything that is not a list of days is every day"""
        for days, expected in (("1234567", DAILY), ("*", DAILY), ("daily", DAILY), ("67", [6, 7])):
            (task,) = planned_tasks("1 30 6 %s pause" % days)
            assert task.args[2] == expected, days

    def test_case_of_action(self, sab):
        (task,) = planned_tasks("1 30 6 1 PAUSE")
        assert task.args[1] == "pause"

    def test_not_planned(self, sab, caplog):
        """A bad schedule does not get in the way of the others"""
        for line, warning in (
            ("0 30 6 1 pause", None),
            ("1 30 6 1", None),
            ("", None),
            ("1 half 6 1 pause", "Bad schedule pause at half:6"),
            ("1 30 six 1 pause", "Bad schedule pause at 30:six"),
            ("1 30 6 1 dance", "Unknown action: dance"),
            ("1 30 6 1 speedlimit", "Unknown action: speedlimit"),
            ("1 30 6 1 enable_server", "Unknown action: enable_server"),
        ):
            caplog.clear()
            assert [task.args[1] for task in planned_tasks(line, "1 0 0 1 resume")] == ["resume"], line
            warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
            assert warnings == ([warning] if warning else []), line


class TestAnalyse:
    @pytest.fixture
    def analyse(self, sab):
        """Determine the state for these schedules"""
        with mock.patch.object(scheduler.kronos, "ThreadedScheduler"):
            instance = scheduler.Scheduler()

        def analyse(*lines, **kwargs):
            cfg.schedules.set(list(lines))
            sab.reset_mock()
            return instance.analyse(**kwargs)

        return analyse

    def test_last_event_counts(self, analyse, monkeypatch):
        """The state is set by the event that happened last, which can be in the week before"""
        lines = ("1 0 10 1 pause_all_low", "1 30 12 13 resume_all_low")
        for weekday, hour, paused in ((1, 9, False), (1, 11, True), (1, 13, False), (2, 11, False), (7, 23, False)):
            set_time(monkeypatch, weekday, hour)
            assert analyse(*lines, priority=LOW_PRIORITY) is paused, (weekday, hour)
            # Order of the schedules makes no difference
            assert analyse(*reversed(lines), priority=LOW_PRIORITY) is paused, (weekday, hour)

    def test_ignored_schedules(self, analyse, monkeypatch):
        set_time(monkeypatch, 1, 12)
        for line, paused in (
            ("1 0 10 1 pause_all_high", True),
            ("1 0 10 * pause_all_high", True),
            ("1 0 10 daily pause_all_high", True),
            ("1 0 10 1 PAUSE_ALL_HIGH", True),
            ("0 0 10 1 pause_all_high", False),
            ("1 0 10 1", False),
            ("1 zero 10 1 pause_all_high", False),
        ):
            assert analyse(line, priority=HIGH_PRIORITY) is paused, line

    def test_state(self, analyse, sab, monkeypatch):
        """Apply everything that should be active at this moment"""
        set_time(monkeypatch, 3, 12)
        server = config.ConfigServer("My server", {"host": "server.test", "enable": 1})
        analyse(
            "1 0 1 1234567 pause ",
            "1 0 2 1234567 pause_post ",
            "1 0 3 1234567 speedlimit 10M",
            "1 0 4 1234567 speedlimit 50",
            "1 0 13 3 speedlimit 1M",
            "1 0 5 1234567 disable_quota ",
            "1 0 6 1234567 disable_server My server",
            "1 0 6 1234567 disable_server gone",
        )
        sab.Downloader.set_paused_state.assert_called_once_with(True)
        sab.PostProcessor.pause.assert_called_once_with()
        sab.Downloader.limit_speed.assert_called_once_with("50")
        sab.BPSMeter.set_status.assert_called_once_with(False, action=False)
        assert server.enable() == 0
        sab.Downloader.update_server.assert_called_once_with("My server")


def test_sort_schedules(sab, monkeypatch):
    """The page lists a schedule once, on its first day. Otherwise it is there for each day, the next one first."""
    late, early, tuesday = "1 0 20 13 pause", "1 30 6 1 resume", "1 0 6 2 pause"
    cfg.schedules.set([late, tuesday, early])
    set_time(monkeypatch, 1, 12)
    assert [item.line for item in scheduler.sort_schedules(all_events=False)] == [early, late, tuesday]
    assert [item.line for item in scheduler.sort_schedules(all_events=True)] == [late, tuesday, late, early]
