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

from unittest.mock import Mock

import pytest

import sabnzbd
import sabnzbd.cfg as cfg
from sabnzbd.scheduler import Scheduler


@pytest.mark.parametrize("limit", ["0", "50%", "1.5M"])
def test_invalid_speed_limit_is_skipped_when_loading_and_replaying_schedules(monkeypatch, limit):
    cfg.schedules.set([f"1 0 8 1 speedlimit {limit}", "1 0 9 1 speedlimit 1..5M"])
    downloader = Mock()
    monkeypatch.setattr(sabnzbd, "Downloader", downloader, raising=False)
    monkeypatch.setattr(sabnzbd, "RSSReader", Mock(), raising=False)
    monkeypatch.setattr(sabnzbd, "BPSMeter", Mock(), raising=False)
    sabnzbd.BPSMeter.get_quota.return_value = (None, 0, 0)
    monkeypatch.setattr(sabnzbd, "PostProcessor", Mock(paused=False), raising=False)
    monkeypatch.setattr(sabnzbd.scheduler.kronos, "ThreadedScheduler", Mock())
    scheduler = Scheduler()
    tasks = scheduler.scheduler.add_daytime_task.call_args_list
    assert [task.kwargs["args"] for task in tasks if task.args[1] == "speedlimit"] == [[limit]]

    scheduler.analyse(was_paused=True)
    downloader.limit_speed.assert_called_once_with(limit)
