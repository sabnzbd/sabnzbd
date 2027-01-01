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
tests.test_bpsmeter - Testing SABnzbd bpsmeter
"""

import logging
import time
from threading import Thread
from types import SimpleNamespace
from unittest import mock

import pytest

import sabnzbd
import sabnzbd.bpsmeter as bpsmeter
from sabnzbd.bpsmeter import BPSMeter
from sabnzbd.utils import kronos

SERVER = "news.example.com"
OTHER_SERVER = "news.example.org"
# Totals are kept per server
STATS = (
    "grand_total",
    "month_total",
    "week_total",
    "day_total",
    "timeline_total",
    "article_stats_tried",
    "article_stats_failed",
)


def stamp(*date_time: int) -> float:
    """Timestamp of a local date and time, given as (year, month, day, hour, minute, second)"""
    return time.mktime((*date_time, *(0,) * (6 - len(date_time)), 0, 0, -1))


def local(timestamp: float) -> str:
    """Readable local date and time, so a failure shows which date was wrong"""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp))


@pytest.fixture
def dst_time_zone(monkeypatch):
    """A time zone where DST starts on 29 March 2026 and ends on 25 October 2026.
    Returns the hour that is skipped when it starts, which happens twice when it ends."""
    try:
        if hasattr(time, "tzset"):
            monkeypatch.setenv("TZ", "CET-1CEST,M3.5.0,M10.5.0/3")
            time.tzset()
        # Windows can only use the time zone of the system
        for month, day, before, after in ((3, 29, 0, 1), (10, 25, 1, 0)):
            if [time.localtime(stamp(2026, month, day, hour)).tm_isdst for hour in (0, 12)] != [before, after]:
                pytest.skip("System time zone does not have the required DST changes")
        # Not the same in all of Europe
        yield next(hour for hour in range(24) if time.localtime(stamp(2026, 3, 29, hour, 30)).tm_hour != hour)
    finally:
        monkeypatch.undo()
        if hasattr(time, "tzset"):
            time.tzset()


@pytest.fixture
def clock(monkeypatch):
    """Clock that only moves when it is told to"""
    now = SimpleNamespace(value=stamp(2026, 1, 1))
    fake_time = SimpleNamespace(
        time=lambda: now.value,
        localtime=lambda t=None: time.localtime(now.value if t is None else t),
        strftime=lambda fmt: time.strftime(fmt, time.localtime(now.value)),
        mktime=time.mktime,
    )
    for module in (bpsmeter, kronos):
        monkeypatch.setattr(module, "time", fake_time)
    return now


@pytest.fixture
def downloader(monkeypatch):
    """Stand in for the Downloader, for the parts that need one"""
    downloader = mock.Mock(paused=False, servers=[SimpleNamespace(id=SERVER)])
    monkeypatch.setattr(sabnzbd, "Downloader", downloader, raising=False)
    return downloader


@pytest.fixture
def notifications(monkeypatch):
    """Messages of the notifications that were sent"""
    messages = []
    monkeypatch.setattr(sabnzbd.notifier, "send_notification", lambda title, msg, category: messages.append(msg))
    return messages


@pytest.fixture(autouse=True)
def admin(monkeypatch):
    """Content of the totals that are read from and saved to the admin folder"""
    stored = SimpleNamespace(data=None, history_size=(0, 0, 0))
    monkeypatch.setattr(sabnzbd.filesystem, "load_admin", lambda _: stored.data)
    monkeypatch.setattr(sabnzbd.filesystem, "save_admin", lambda data, _: setattr(stored, "data", data))
    # Used when there is nothing that can be read
    pool = mock.MagicMock()
    pool.connection.return_value.__enter__.return_value.get_history_size = lambda: stored.history_size
    monkeypatch.setattr(sabnzbd, "db_pool", pool)
    return stored


class TestDates:
    @pytest.mark.parametrize(
        "now, tomorrow, this_week, next_week, this_month, next_month",
        [
            # No DST change nearby
            ((2026, 1, 14, 12), (2026, 1, 15), (2026, 1, 12), (2026, 1, 19), (2026, 1, 1), (2026, 2, 1)),
            # Last day of the year
            ((2026, 12, 31, 23, 59, 59), (2027, 1, 1), (2026, 12, 28), (2027, 1, 4), (2026, 12, 1), (2027, 1, 1)),
            # The very start of a week and month
            ((2026, 6, 1), (2026, 6, 2), (2026, 6, 1), (2026, 6, 8), (2026, 6, 1), (2026, 7, 1)),
            # Day of 23 hours, before and after the change
            ((2026, 3, 29, 1), (2026, 3, 30), (2026, 3, 23), (2026, 3, 30), (2026, 3, 1), (2026, 4, 1)),
            ((2026, 3, 29, 12), (2026, 3, 30), (2026, 3, 23), (2026, 3, 30), (2026, 3, 1), (2026, 4, 1)),
            # Day of 25 hours, before and after the change
            ((2026, 10, 25, 1), (2026, 10, 26), (2026, 10, 19), (2026, 10, 26), (2026, 10, 1), (2026, 11, 1)),
            ((2026, 10, 25, 12), (2026, 10, 26), (2026, 10, 19), (2026, 10, 26), (2026, 10, 1), (2026, 11, 1)),
            # DST changes later in the month
            ((2026, 3, 1, 12), (2026, 3, 2), (2026, 2, 23), (2026, 3, 2), (2026, 3, 1), (2026, 4, 1)),
            ((2026, 10, 1, 12), (2026, 10, 2), (2026, 9, 28), (2026, 10, 5), (2026, 10, 1), (2026, 11, 1)),
        ],
    )
    def test_start_of_period(self, dst_time_zone, now, tomorrow, this_week, next_week, this_month, next_month):
        now = stamp(*now)
        assert local(bpsmeter.tomorrow(now)) == local(stamp(*tomorrow))
        assert local(bpsmeter.this_week(now)) == local(stamp(*this_week))
        assert local(bpsmeter.next_week(now)) == local(stamp(*next_week))
        assert local(bpsmeter.this_month(now)) == local(stamp(*this_month))
        assert local(bpsmeter.next_month(now)) == local(stamp(*next_month))


class TestNextReset:
    @staticmethod
    def next_reset(now, period, day=1, hour=0, minute=0):
        meter = BPSMeter()
        meter.q_period = period
        meter.q_day = day
        meter.q_hour = hour
        meter.q_minute = minute
        meter.next_reset(stamp(*now))
        return local(meter.q_time)

    def test_monthly_reset_on_last_day_of_short_month(self):
        # Just after the reset on 30 November, the next one is 31 December
        assert self.next_reset((2026, 11, 30, 0, 0, 5), "m", 31) == "2026-12-31 00:00:00"
        # Before it, the reset is on the last day of November
        assert self.next_reset((2026, 11, 15, 12), "m", 31) == "2026-11-30 00:00:00"
        # Leap year
        assert self.next_reset((2028, 1, 31, 12), "m", 31) == "2028-02-29 00:00:00"

    @pytest.mark.parametrize(
        "now, period, day, expected",
        [
            # The reset is at 06:30, on Wednesday 14 January it is still to come
            ((2026, 1, 14, 6, 29, 59), "d", 1, "2026-01-14 06:30:00"),
            ((2026, 1, 14, 6, 30, 0), "d", 1, "2026-01-15 06:30:00"),
            ((2026, 1, 14, 6, 29, 59), "w", 3, "2026-01-14 06:30:00"),
            ((2026, 1, 14, 6, 30, 0), "w", 3, "2026-01-21 06:30:00"),
            ((2026, 1, 14, 12), "w", 2, "2026-01-20 06:30:00"),
            ((2026, 1, 14, 12), "w", 7, "2026-01-18 06:30:00"),
            ((2026, 1, 14, 6, 29, 59), "m", 14, "2026-01-14 06:30:00"),
            ((2026, 1, 14, 6, 30, 0), "m", 14, "2026-02-14 06:30:00"),
            ((2026, 1, 14, 12), "m", 20, "2026-01-20 06:30:00"),
            ((2026, 12, 14, 12), "m", 2, "2027-01-02 06:30:00"),
        ],
    )
    def test_reset_time(self, now, period, day, expected):
        assert self.next_reset(now, period, day, 6, 30) == expected

    @pytest.mark.parametrize(
        "now, period, day, expected",
        [
            ((2026, 3, 29, 0, 0, 5), "d", 1, "2026-03-30 00:00:00"),
            ((2026, 3, 23, 0, 0, 5), "w", 1, "2026-03-30 00:00:00"),
            ((2026, 3, 1, 0, 0, 5), "m", 1, "2026-04-01 00:00:00"),
            ((2026, 10, 25, 0, 0, 5), "d", 1, "2026-10-26 00:00:00"),
            ((2026, 10, 19, 0, 0, 5), "w", 1, "2026-10-26 00:00:00"),
            ((2026, 10, 25, 12), "w", 5, "2026-10-30 00:00:00"),
            ((2026, 10, 1, 0, 0, 5), "m", 1, "2026-11-01 00:00:00"),
            ((2026, 10, 15, 0, 0, 5), "m", 15, "2026-11-15 00:00:00"),
        ],
    )
    def test_dst_change(self, dst_time_zone, now, period, day, expected):
        assert self.next_reset(now, period, day) == expected

    @pytest.mark.parametrize("period, day", [("d", 1), ("w", 7), ("m", 25)])
    def test_hour_that_happens_twice(self, dst_time_zone, period, day):
        """When DST ends, for example 02:15 happens before and after the first 02:30"""
        meter = BPSMeter()
        meter.q_period = period
        meter.q_day = day
        meter.q_hour = dst_time_zone
        meter.q_minute = 30

        first = stamp(2026, 10, 25) + dst_time_zone * 3600 + 15 * 60
        meter.next_reset(first)
        assert meter.q_time == first + 15 * 60

        second = first + 3600
        assert local(first) == local(second) == f"2026-10-25 0{dst_time_zone}:15:00"
        meter.next_reset(second)
        assert (
            local(meter.q_time)
            == {
                "d": f"2026-10-26 0{dst_time_zone}:30:00",
                "w": f"2026-11-01 0{dst_time_zone}:30:00",
                "m": f"2026-11-25 0{dst_time_zone}:30:00",
            }[period]
        )

    def test_monthly_quota_is_reset_once_a_month(self, dst_time_zone, clock, config_env):
        """The scheduler checks the quota every day, also in the month when DST ends"""
        meter = BPSMeter()
        meter.have_quota = True
        meter.next_reset(stamp(2026, 9, 30, 12))

        resets = []
        for day in range(1, 32):
            clock.value = stamp(2026, 10, day, 0, 0, 1)
            meter.left = -1.0
            meter.reset_quota()
            if meter.left != -1.0:
                resets.append(day)
        assert resets == [1]


class TestScheduledReset:
    """The scheduler checks the quota once a day, so it has to be at the time of the reset"""

    @pytest.mark.parametrize(
        "now, time_of_day, today, tomorrow",
        [
            # No DST change nearby
            ((2026, 1, 14, 12), (12, 30), (2026, 1, 14, 12, 30), (2026, 1, 15, 12, 30)),
            ((2026, 1, 14, 12), (12, 0), (2026, 1, 15, 12, 0), (2026, 1, 15, 12, 0)),
            ((2026, 12, 31, 12), (0, 0), (2027, 1, 1), (2027, 1, 1)),
            # DST starts
            ((2026, 3, 28, 12), (0, 0), (2026, 3, 29), (2026, 3, 29)),
            ((2026, 3, 28, 12), (6, 30), (2026, 3, 29, 6, 30), (2026, 3, 29, 6, 30)),
            ((2026, 3, 29, 0, 0, 1), (6, 30), (2026, 3, 29, 6, 30), (2026, 3, 30, 6, 30)),
            # DST ends
            ((2026, 10, 24, 12), (0, 0), (2026, 10, 25), (2026, 10, 25)),
            ((2026, 10, 24, 12), (6, 30), (2026, 10, 25, 6, 30), (2026, 10, 25, 6, 30)),
            ((2026, 10, 25, 0, 0, 1), (6, 30), (2026, 10, 25, 6, 30), (2026, 10, 26, 6, 30)),
        ],
    )
    def test_schedule_time(self, dst_time_zone, clock, now, time_of_day, today, tomorrow):
        clock.value = stamp(*now)
        task = kronos.DayTaskRescheduler(time_of_day)
        assert local(task.get_schedule_time(True)) == local(stamp(*today))
        assert local(task.get_schedule_time(False)) == local(stamp(*tomorrow))

    def test_schedule_time_that_is_skipped(self, dst_time_zone, clock):
        """Runs an hour later on the day that DST starts"""
        clock.value = stamp(2026, 3, 28, 12)
        task = kronos.DayTaskRescheduler((dst_time_zone, 30))
        for today in (True, False):
            assert local(task.get_schedule_time(today)) == f"2026-03-29 0{dst_time_zone + 1}:30:00"

    @pytest.mark.parametrize("month, day", [(3, 29), (10, 25)])
    @pytest.mark.parametrize("period", ["d", "w", "m"])
    @pytest.mark.parametrize("hour, minute", [(0, 0), (1, 30), (2, 30), (3, 0), (6, 30), (12, 0), (23, 30)])
    def test_reset_on_the_day_dst_changes(self, dst_time_zone, clock, config_env, month, day, period, hour, minute):
        """The quota is reset on the day of the change, not a day later or twice"""
        clock.value = stamp(2026, month, day - 2, 12)
        meter = BPSMeter()
        meter.have_quota = True
        meter.q_period = period
        meter.q_day = {"d": 1, "w": 7, "m": day}[period]
        meter.q_hour = hour
        meter.q_minute = minute
        meter.next_reset()

        resets = []
        task = kronos.DayTaskRescheduler((hour, minute))
        clock.value = task.get_schedule_time(True)
        while clock.value < stamp(2026, month, day + 2, 12):
            meter.left = -1.0
            meter.reset_quota()
            if meter.left != -1.0:
                resets.append(time.localtime(clock.value).tm_mday)
            clock.value = task.get_schedule_time(False)

        if period == "d":
            # Depending on the time, the first and last one are just outside these days
            assert resets == list(range(resets[0], resets[0] + len(resets)))
            assert day in resets
        else:
            assert resets == [day]


class TestUpdate:
    def test_counters_survive_the_day_dst_ends(self, dst_time_zone, clock, downloader):
        """On a day of 25 hours, midnight is not 24 hours after the previous one"""
        clock.value = stamp(2026, 10, 25, 0, 0, 1)
        meter = BPSMeter()
        meter.init_server_stats(SERVER)

        for hour in range(24):
            clock.value = stamp(2026, 10, 25, hour, 30)
            meter.update(SERVER, 1)
            meter.update()
        assert meter.day_total[SERVER] == 24
        assert meter.week_total[SERVER] == 24

        clock.value = stamp(2026, 10, 26, 0, 0, 1)
        meter.update()
        assert meter.day_total[SERVER] == 0
        assert meter.week_total[SERVER] == 0
        assert meter.month_total[SERVER] == 24
        assert meter.timeline_total[SERVER] == {"2026-10-25": 24, "2026-10-26": 0}

    def test_counters_start_again_on_time_after_dst_started(self, dst_time_zone, clock, downloader):
        clock.value = stamp(2026, 3, 1, 12)
        meter = BPSMeter()
        meter.init_server_stats(SERVER)

        for month, day in ((3, 28), (3, 29), (3, 30), (3, 31), (4, 1)):
            clock.value = stamp(2026, month, day, 0, 0, 1)
            meter.update()
            meter.update(SERVER, day)
            meter.update()
        assert meter.timeline_total[SERVER]["2026-03-30"] == 30
        assert meter.day_total[SERVER] == 1
        assert meter.week_total[SERVER] == 30 + 31 + 1
        assert meter.month_total[SERVER] == 1

    def test_new_day_includes_servers_that_are_no_longer_active(self, clock, downloader):
        """A server can still receive data while it is being disabled"""
        meter = BPSMeter()
        meter.init_server_stats(SERVER)
        downloader.servers = []

        clock.value += 24 * 3600 + 1
        meter.update(SERVER, 10)
        meter.update()
        meter.register_server_article_tried(SERVER)
        assert meter.day_total[SERVER] == 10
        assert meter.article_stats_tried[SERVER][meter.day_label] == 1

    def test_speed_and_quota(self, clock, downloader, notifications):
        meter = BPSMeter()
        meter.init_server_stats(SERVER)
        meter.init_server_stats(OTHER_SERVER)
        meter.have_quota = True
        meter.quota = meter.left = 1000.0

        # The average speed of the last seconds
        for amount, left, speed in ((600, 400, 600), (200, 200, 400), (400, -200, 400)):
            downloader.pause.assert_not_called()
            clock.value += 1
            meter.update(SERVER, amount)
            meter.update()
            assert meter.left == left
            assert meter.bps == meter.server_bps[SERVER] == pytest.approx(speed, rel=1e-3), amount
        assert meter.server_bps[OTHER_SERVER] == 0
        downloader.pause.assert_called_once_with()
        assert notifications == ["Quota limit warning (80%)", "Quota spent, pausing downloading"]

    @pytest.mark.parametrize("refresh_rate, expected", [(0, 275), (1, 275), (5, 55)])
    def test_bps_list(self, config_env, clock, refresh_rate, expected):
        sabnzbd.cfg.refresh_rate.set(refresh_rate)
        meter = BPSMeter()
        meter.bps_list.extend([9] * 275)
        assert meter.get_bps_list() == [9] * expected

        # Nothing was recorded while the Downloader was idle
        clock.value += 1000
        assert meter.get_bps_list() == [0] * expected


class TestThreads:
    """The Downloader, its receive threads and the interface all use the counters"""

    @pytest.fixture
    def during_init(self, monkeypatch, downloader):
        """Call a function in another thread, at the moment the counters of a server are not complete yet"""
        errors = []
        threads = []

        def call_during_init(meter_function):
            def call():
                try:
                    meter_function()
                except Exception as err:
                    errors.append(repr(err))

            original = BPSMeter.init_server_stats

            def init_server_stats(self, server):
                if not threads:
                    threads.append(Thread(target=call, daemon=True))
                    threads[0].start()
                    # It either fails right away, or waits until the counters are complete
                    threads[0].join(timeout=0.2)
                original(self, server)

            monkeypatch.setattr(BPSMeter, "init_server_stats", init_server_stats)

        yield call_during_init

        threads[0].join(timeout=5)
        assert not threads[0].is_alive()
        assert not errors

    @pytest.mark.parametrize("result", ["tried", "failed"])
    def test_article_during_start_of_new_day(self, during_init, clock, result):
        meter = BPSMeter()
        meter.init_server_stats(SERVER)
        clock.value += 24 * 3600 + 1
        during_init(lambda: getattr(meter, "register_server_article_" + result)(SERVER))
        meter.update()

    def test_update_while_clearing_server(self, during_init, admin):
        meter = BPSMeter()
        meter.init_server_stats(SERVER)
        meter.update(SERVER, 10)
        during_init(meter.update)
        meter.clear_server(SERVER)


class TestServerStats:
    def test_clear_server(self, admin):
        meter = BPSMeter()
        for server in (SERVER, OTHER_SERVER):
            meter.init_server_stats(server)
            meter.update(server, 10)
            meter.register_server_article_tried(server)
            meter.register_server_article_failed(server)
        meter.update()
        assert meter.amounts(SERVER) == meter.amounts(OTHER_SERVER)
        before = meter.amounts(OTHER_SERVER)

        meter.clear_server(SERVER)
        no_data = {meter.day_label: 0}
        assert meter.amounts(SERVER) == (0, 0, 0, 0, no_data, no_data, no_data)
        assert meter.amounts(OTHER_SERVER) == before
        assert admin.data

    def test_init_keeps_existing_counters(self):
        meter = BPSMeter()
        for _ in range(2):
            meter.init_server_stats(SERVER)
            meter.update(SERVER, 10)
            meter.update()
            meter.register_server_article_tried(SERVER)
        assert meter.amounts(SERVER)[:5] == (20, 20, 20, 20, {meter.day_label: 20})
        assert meter.article_stats_tried[SERVER] == {meter.day_label: 2}


@pytest.mark.usefixtures("config_env", "notifications")
class TestRead:
    """The totals are read before the Downloader exists"""

    @pytest.fixture(autouse=True)
    def no_downloader(self, monkeypatch):
        monkeypatch.delattr(sabnzbd, "Downloader", raising=False)

    @staticmethod
    def store(admin, **changes):
        """Save totals of a quota of 1000 with 400 left, and return the meter that saved them"""
        meter = BPSMeter()
        # There is no Downloader to pause
        meter.have_quota = False
        meter.init_server_stats(SERVER)
        meter.update(SERVER, 5000)
        meter.update()
        meter.register_server_article_tried(SERVER)
        meter.quota = 1000.0
        meter.left = 400.0
        meter.q_time = time.time() + 3600
        for name, value in changes.items():
            setattr(meter, name, value)
        meter.save()
        return meter

    @staticmethod
    def assert_same_stats(meter, stored):
        for name in STATS:
            assert getattr(meter, name) == getattr(stored, name), name

    @pytest.mark.parametrize("quota_resume", [False, True])
    @pytest.mark.parametrize(
        "quota_size, changes, left",
        [
            ("1000", {}, 400.0),
            # The period ended while SABnzbd was not running
            ("1000", {"q_time": 1.0}, 1000.0),
            ("1000", {"q_time": 1.0, "left": -5.0}, 1000.0),
            ("2000", {"q_time": 1.0}, 2000.0),
            # Also a new day
            ("1000", {"end_of_day": 1.0}, 400.0),
            ("1000", {"end_of_day": 1.0, "q_time": 1.0}, 1000.0),
        ],
    )
    def test_quota(self, admin, quota_size, changes, left, quota_resume):
        sabnzbd.cfg.quota_size.set(quota_size)
        sabnzbd.cfg.quota_resume.set(quota_resume)
        stored = self.store(admin, **changes)

        meter = BPSMeter()
        self.assert_same_stats(meter, stored)
        assert meter.have_quota
        assert meter.left == left
        assert meter.q_time > time.time()

    @pytest.mark.parametrize("quota_size, left", [("2000", 1400.0), ("700", 100.0), ("500", -100.0)])
    @pytest.mark.parametrize("changes", [{}, {"end_of_day": 1.0}])
    def test_quota_size_changed(self, request, admin, quota_size, left, changes):
        """Changed in the ini-file while SABnzbd was not running, applied when the Scheduler starts"""
        sabnzbd.cfg.quota_size.set(quota_size)
        stored = self.store(admin, **changes)

        meter = BPSMeter()
        self.assert_same_stats(meter, stored)

        # Starts paused, until the Scheduler has determined the state
        downloader = request.getfixturevalue("downloader")
        downloader.paused = True
        meter.get_quota()
        assert meter.quota == float(quota_size)
        assert meter.left == left
        assert meter.grand_total == {SERVER: 5000}
        downloader.pause.assert_not_called()
        downloader.resume.assert_not_called()

    def test_quota_removed(self, admin):
        stored = self.store(admin)
        meter = BPSMeter()
        self.assert_same_stats(meter, stored)
        assert not meter.have_quota
        assert meter.quota == meter.left == 0

    def test_nothing_stored(self, admin, caplog):
        sabnzbd.cfg.quota_size.set("1000")
        admin.history_size = (111, 22, 3)
        with caplog.at_level(logging.INFO):
            meter = BPSMeter()
        assert meter.get_sums() == (111, 22, 3, 0)
        assert meter.quota == meter.left == 1000.0
        assert "Traceback" not in caplog.text

    @pytest.mark.parametrize("data", [(1, 2, 3), "not the totals", 5])
    def test_invalid_data(self, admin, caplog, data):
        admin.data = data
        admin.history_size = (111, 22, 3)
        with caplog.at_level(logging.INFO):
            meter = BPSMeter()
        assert meter.get_sums() == (111, 22, 3, 0)
        # Losing the statistics should never go unnoticed
        assert "Traceback" in caplog.text

    def test_data_from_older_versions(self, admin):
        self.store(admin, timeline_total={SERVER: {"2020-01-01": None, "2020-01-02": 5}})
        # Article statistics were added later
        admin.data = admin.data[:12]
        meter = BPSMeter()
        assert meter.timeline_total == {SERVER: {"2020-01-01": 0, "2020-01-02": 5}}
        assert meter.grand_total == {SERVER: 5000}
        assert meter.article_stats_tried == {}


@pytest.mark.usefixtures("config_env")
class TestQuota:
    @pytest.mark.parametrize(
        "period, day, expected",
        [
            ("m", "", (1, 0, 0)),
            ("m", "13", (13, 0, 0)),
            ("m", "13 6:30", (13, 6, 30)),
            ("m", "45", (31, 0, 0)),
            ("w", "0 23:59", (1, 23, 59)),
            ("w", "9", (7, 0, 0)),
            ("d", "5 6:30", (1, 6, 30)),
            # Not an existing time
            ("d", "24:00", (1, 23, 59)),
            ("d", "25:99", (1, 23, 59)),
            ("d", "6:75", (1, 6, 59)),
        ],
    )
    def test_reset_moment(self, downloader, period, day, expected):
        sabnzbd.cfg.quota_size.set("1000")
        sabnzbd.cfg.quota_period.set(period)
        sabnzbd.cfg.quota_day.set(day)
        meter = BPSMeter()
        meter.have_quota = True
        handler, hour, minute = meter.get_quota()
        assert handler is bpsmeter.quota_handler
        assert (hour, minute) == expected[1:]
        assert (meter.q_day, meter.q_hour, meter.q_minute) == expected
        assert time.localtime(meter.q_time)[3:5] == expected[1:]

    def test_new_quota_counts_what_was_already_used(self, downloader):
        meter = BPSMeter()
        meter.day_total, meter.week_total, meter.month_total = {SERVER: 100}, {SERVER: 200}, {SERVER: 300}
        sabnzbd.cfg.quota_size.set("1000")
        for period, left in (("d", 900), ("w", 800), ("m", 700)):
            meter.have_quota, meter.quota = False, 0.0
            sabnzbd.cfg.quota_period.set(period)
            meter.change_quota()
            assert meter.left == left, period

    def test_one_notification_per_threshold(self, downloader, notifications):
        meter = BPSMeter()
        meter.quota = 100.0
        sent = {}
        for used in (0, 74, 75, 80, 89, 90, 95, 99, 100, 101, 110):
            meter.left = 100.0 - used
            meter.check_quota()
            if notifications:
                sent[used] = notifications.copy()
                notifications.clear()
        assert sent == {
            75: ["Quota limit warning (75%)"],
            90: ["Quota limit warning (90%)"],
            100: ["Quota spent, pausing downloading"],
        }

    @pytest.mark.parametrize("quota_resume", [False, True])
    def test_reset_quota_resumes(self, downloader, notifications, quota_resume):
        sabnzbd.cfg.quota_size.set("1000")
        sabnzbd.cfg.quota_resume.set(quota_resume)
        meter = BPSMeter()
        meter.have_quota = True

        # Not time yet
        meter.left = 0.0
        meter.q_time = time.time() + 3600
        meter.reset_quota()
        assert meter.left == 0
        downloader.resume.assert_not_called()

        meter.q_time = 1.0
        meter.reset_quota()
        assert meter.left == 1000.0
        assert meter.q_time > time.time()
        assert downloader.resume.called == quota_resume
        assert len(notifications) == quota_resume
