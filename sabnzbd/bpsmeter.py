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
sabnzbd.bpsmeter - bpsmeter
"""

import time
import logging
from threading import RLock
import re
from calendar import monthrange
from collections import deque
from datetime import datetime, timedelta
from itertools import islice, repeat
from typing import Optional

import sabnzbd
from sabnzbd.constants import BYTES_FILE_NAME, KIBI
from sabnzbd.misc import to_units
import sabnzbd.cfg as cfg
from sabnzbd.decorators import synchronized

BPS_LIST_MAX = 275

RE_DAY = re.compile(r"^\s*(\d+)[^:]*")
RE_HHMM = re.compile(r"(\d+):(\d+)\s*$")

# The counters are used by the Downloader, its receive threads and the interface
BPSMETER_LOCK = RLock()


def midnight(t: float) -> datetime:
    """Return start of the day in local time. It has no time zone on purpose, so calculations follow
    the calendar. A day does not always have 24 hours, because of the changes to and from DST."""
    return datetime.fromtimestamp(t).replace(hour=0, minute=0, second=0, microsecond=0, fold=0)


def tomorrow(t: float) -> float:
    """Return timestamp for tomorrow (midnight)"""
    return (midnight(t) + timedelta(days=1)).timestamp()


def this_week(t: float) -> float:
    """Return timestamp for start of this week (monday)"""
    today = midnight(t)
    return (today - timedelta(days=today.weekday())).timestamp()


def next_week(t: float) -> float:
    """Return timestamp for start of next week (monday)"""
    today = midnight(t)
    return (today + timedelta(days=7 - today.weekday())).timestamp()


def this_month(t: float) -> float:
    """Return timestamp for start of this month"""
    return midnight(t).replace(day=1).timestamp()


def next_month(t: float) -> float:
    """Return timestamp for start of next month"""
    return first_of_next_month(midnight(t)).timestamp()


def first_of_next_month(date: datetime) -> datetime:
    """Return the same time on the first day of next month"""
    return (date.replace(day=1) + timedelta(days=31)).replace(day=1)


def day_of_month(date: datetime, day: int) -> datetime:
    """Return the same time on this day of the month, or on the last day if the month is too short"""
    return date.replace(day=min(day, monthrange(date.year, date.month)[1]))


class BPSMeter:
    __slots__ = (
        "start_time",
        "log_time",
        "speed_log_time",
        "last_update",
        "bps",
        "bps_list",
        "server_bps",
        "cached_amount",
        "sum_cached_amount",
        "day_total",
        "week_total",
        "month_total",
        "grand_total",
        "timeline_total",
        "article_stats_tried",
        "article_stats_failed",
        "delayed_assembler",
        "day_label",
        "end_of_day",
        "end_of_week",
        "end_of_month",
        "q_day",
        "q_period",
        "quota",
        "left",
        "have_quota",
        "q_time",
        "q_hour",
        "q_minute",
        "quota_enabled",
        "quota_notifications_sent",
    )

    def __init__(self):
        t = time.time()
        self.start_time = t
        self.log_time = t
        self.speed_log_time = t
        self.last_update = t
        self.bps = 0.0
        self.bps_list: deque[int] = deque(repeat(0, BPS_LIST_MAX), maxlen=BPS_LIST_MAX)

        self.server_bps: dict[str, float] = {}
        self.cached_amount: dict[str, int] = {}
        self.sum_cached_amount: int = 0
        self.day_total: dict[str, int] = {}
        self.week_total: dict[str, int] = {}
        self.month_total: dict[str, int] = {}
        self.grand_total: dict[str, int] = {}

        self.timeline_total: dict[str, dict[str, int]] = {}

        self.article_stats_tried: dict[str, dict[str, int]] = {}
        self.article_stats_failed: dict[str, dict[str, int]] = {}

        self.delayed_assembler: int = 0

        self.day_label: str = time.strftime("%Y-%m-%d")
        self.end_of_day: float = tomorrow(t)  # Time that current day will end
        self.end_of_week: float = next_week(t)  # Time that current week will end
        self.end_of_month: float = next_month(t)  # Time that current month will end
        self.q_day = 1  # Day of quota reset
        self.q_period = "m"  # Daily/Weekly/Monthly quota = d/w/m
        self.quota = 0.0  # Quota
        self.left = 0.0  # Remaining quota
        self.have_quota = False  # Flag for quota active
        self.q_time = 0  # Next reset time for quota
        self.q_hour = 0  # Quota reset hour
        self.q_minute = 0  # Quota reset minute
        self.quota_enabled: bool = True  # Scheduled quota enable/disable
        self.quota_notifications_sent: float = 0.0  # Used percentage at the last check for notifications

        self.read()

    def save(self):
        """Save admin to disk"""
        sabnzbd.filesystem.save_admin(
            (
                self.last_update,
                self.grand_total,
                self.day_total,
                self.week_total,
                self.month_total,
                self.end_of_day,
                self.end_of_week,
                self.end_of_month,
                self.quota,
                self.left,
                self.q_time,
                self.timeline_total,
                self.article_stats_tried,
                self.article_stats_failed,
            ),
            BYTES_FILE_NAME,
        )

    def defaults(self):
        """Get the latest data from the database and assign to a fake server"""
        logging.debug("Setting default BPS meter values")
        with sabnzbd.db_pool.connection() as history_db:
            grand, month, week = history_db.get_history_size()
        self.grand_total = {}
        self.month_total = {}
        self.week_total = {}
        self.day_total = {}
        if grand:
            self.grand_total["x"] = grand
        if month:
            self.month_total["x"] = month
        if week:
            self.week_total["x"] = week
        self.quota = self.left = cfg.quota_size.get_float()

    def read(self):
        """Read admin from disk. The Downloader does not exist yet, so nothing here can use it"""
        self.have_quota = bool(cfg.quota_size())
        data = sabnzbd.filesystem.load_admin(BYTES_FILE_NAME)
        if data is None:
            self.defaults()
            return

        try:
            (
                self.last_update,
                self.grand_total,
                self.day_total,
                self.week_total,
                self.month_total,
                self.end_of_day,
                self.end_of_week,
                self.end_of_month,
                self.quota,
                self.left,
                self.q_time,
                self.timeline_total,
            ) = data[:12]

            # Article statistics were only added in 3.2.x
            if len(data) > 12:
                self.article_stats_tried, self.article_stats_failed = data[12:14]

            # Clean the data, it could have invalid values in older versions
            for timeline in self.timeline_total.values():
                for day, amount in timeline.items():
                    if not isinstance(amount, int):
                        timeline[day] = 0
        except Exception:
            logging.info("Could not use the data in %s", BYTES_FILE_NAME, exc_info=True)
            self.defaults()
            return

        # A changed quota size is handled by get_quota, when the Scheduler is created
        if self.have_quota:
            self.reset_quota(allow_resume=False)
        else:
            self.quota = self.left = 0.0

    @synchronized(BPSMETER_LOCK)
    def init_server_stats(self, server: str):
        """Initialize counters for "server" """
        self.server_bps.setdefault(server, 0.0)
        for total in (self.cached_amount, self.day_total, self.week_total, self.month_total, self.grand_total):
            total.setdefault(server, 0)
        for daily in (self.timeline_total, self.article_stats_tried, self.article_stats_failed):
            daily.setdefault(server, {}).setdefault(self.day_label, 0)

    def update(self, server: Optional[str] = None, amount: int = 0):
        """Update counters for "server" with "amount" bytes"""
        # Add amount to temporary storage
        if server:
            with BPSMETER_LOCK:
                self.cached_amount[server] += amount
                self.sum_cached_amount += amount
            return

        t = time.time()
        quota_spent = False

        with BPSMETER_LOCK:
            if t > self.end_of_day:
                # Current day passed, get new end of day
                self.day_label = time.strftime("%Y-%m-%d")
                self.end_of_day = tomorrow(t) - 1.0
                self.day_total = {}

                # Reset delayed counters so they don't go too high
                self.delayed_assembler = 0

                # Check end of week and end of month
                if t > self.end_of_week:
                    self.week_total = {}
                    self.end_of_week = next_week(t) - 1.0
                if t > self.end_of_month:
                    self.month_total = {}
                    self.end_of_month = next_month(t) - 1.0

                # Need to reset all counters, also of servers that are no longer active
                for srv in self.cached_amount:
                    self.init_server_stats(srv)

            # Cache dict references for faster access
            day_total = self.day_total
            week_total = self.week_total
            month_total = self.month_total
            grand_total = self.grand_total
            timeline_total = self.timeline_total
            cached_amount = self.cached_amount
            server_bps = self.server_bps

            start_time = self.start_time
            last_update = self.last_update
            # Minimum epsilon to avoid division by zero
            dt_total = max(t - start_time, 1e-6)
            dt_last = max(last_update - start_time, 1e-6)

            # Add amounts that have been stored temporarily to statistics
            for srv, cached in cached_amount.items():
                if cached:
                    day_total[srv] += cached
                    week_total[srv] += cached
                    month_total[srv] += cached
                    grand_total[srv] += cached
                    timeline_total[srv][self.day_label] += cached

                    # Reset for next time
                    cached_amount[srv] = 0

                # Update server bps
                server_bps[srv] = (server_bps[srv] * dt_last + cached) / dt_total

            # Quota check
            total_cached = self.sum_cached_amount
            if self.have_quota and self.quota_enabled:
                self.left -= total_cached
                quota_spent = True

            # Speedometer
            self.bps = (self.bps * dt_last + total_cached) / dt_total

            self.sum_cached_amount = 0
            self.last_update = t

            check_time = t - 5.0

            if start_time < check_time:
                self.start_time = check_time

            if self.bps < 0.01:
                self.reset()

            elif self.log_time < check_time:
                logging.debug("Speed: %sB/s", to_units(self.bps))
                self.log_time = t

            if self.speed_log_time < (t - 1.0):
                self.add_empty_time()
                self.bps_list.append(int(self.bps / KIBI))
                self.speed_log_time = t

        # Pausing reaches back into the Downloader, so it happens after the lock is released
        if quota_spent:
            self.check_quota()

    @synchronized(BPSMETER_LOCK)
    def register_server_article_tried(self, server: str):
        """Keep track how many articles were tried for each server"""
        self.article_stats_tried[server][self.day_label] += 1

    @synchronized(BPSMETER_LOCK)
    def register_server_article_failed(self, server: str):
        """Keep track how many articles failed for each server"""
        self.article_stats_failed[server][self.day_label] += 1

    @synchronized(BPSMETER_LOCK)
    def reset(self):
        """Reset the speed, in total and of every server"""
        self.start_time = self.log_time = self.last_update = time.time()
        self.bps = 0.0
        for server in self.server_bps:
            self.server_bps[server] = 0.0

    def add_empty_time(self):
        # Extra zeros, but never more than the maximum!
        t = time.time()
        nr_diffs = min(int(t - self.speed_log_time), BPS_LIST_MAX)
        if nr_diffs > 1:
            # The deque trims itself to the max-length, dropping the oldest entries
            self.bps_list.extend(repeat(0, nr_diffs))
            self.speed_log_time = t

    def get_sums(self):
        """return tuple of grand, month, week, day totals"""
        return (
            sum(self.grand_total.values()),
            sum(self.month_total.values()),
            sum(self.week_total.values()),
            sum(self.day_total.values()),
        )

    def amounts(self, server: str):
        """Return grand, month, week, day and article totals for specified server"""
        return (
            self.grand_total.get(server, 0),
            self.month_total.get(server, 0),
            self.week_total.get(server, 0),
            self.day_total.get(server, 0),
            self.timeline_total.get(server, {}),
            self.article_stats_tried.get(server, {}),
            self.article_stats_failed.get(server, {}),
        )

    def clear_server(self, server: str):
        """Clean counters for specified server"""
        with BPSMETER_LOCK:
            for stats in (
                self.day_total,
                self.week_total,
                self.month_total,
                self.grand_total,
                self.timeline_total,
                self.article_stats_tried,
                self.article_stats_failed,
            ):
                stats.pop(server, None)
            self.init_server_stats(server)
        self.save()

    @synchronized(BPSMETER_LOCK)
    def get_bps_list(self):
        self.add_empty_time()
        # We record every second, but display at the user's refresh-rate
        return list(islice(self.bps_list, 0, None, cfg.refresh_rate() or 1))

    def check_quota(self):
        """Pause the queue when all quota is spent
        Notify at specific quota usages (75%, 90%, 100%)
        """
        if self.left <= 0.0:
            if not sabnzbd.Downloader.paused:
                sabnzbd.Downloader.pause()
                logging.warning(T("Quota spent, pausing downloading"))

        # Guard against zero division
        if self.quota:
            # Check for quota notifications (75%, 90%, 100%)
            # Only send notification for the highest applicable threshold that hasn't been notified yet
            used_percentage = ((self.quota - self.left) / self.quota) * 100
            if used_percentage >= 100 > self.quota_notifications_sent:
                sabnzbd.notifier.send_notification(T("Quota"), T("Quota spent, pausing downloading"), "quota")
            elif any(used_percentage >= limit > self.quota_notifications_sent for limit in (90, 75)):
                sabnzbd.notifier.send_notification(
                    T("Quota"),
                    T("Quota limit warning (%d%%)") % used_percentage,
                    "quota",
                )
            self.quota_notifications_sent = used_percentage

    def reset_quota(self, force: bool = False, allow_resume: bool = True):
        """Reset the quota if it's time to do so, optionally resuming"""
        if force or (self.have_quota and time.time() > (self.q_time - 50)):
            self.quota = self.left = cfg.quota_size.get_float()
            self.quota_notifications_sent = 0.0
            logging.info("Quota was reset to %s", self.quota)
            if allow_resume and cfg.quota_resume():
                logging.info("Auto-resume due to quota reset")
                sabnzbd.notifier.send_notification(T("Quota"), T("Downloading resumed after quota reset"), "quota")
                sabnzbd.Downloader.resume()
            self.next_reset()

    def next_reset(self, t: Optional[float] = None):
        """Determine next reset time"""
        t = t or time.time()
        now = datetime.fromtimestamp(t)
        reset = now.replace(hour=self.q_hour, minute=self.q_minute, second=0, microsecond=0, fold=0)
        # Compare timestamps, because the local time can happen twice when DST ends
        if self.q_period == "d":
            if reset.timestamp() <= t:
                reset += timedelta(days=1)
        elif self.q_period == "w":
            reset += timedelta(days=self.q_day - now.isoweekday())
            if reset.timestamp() <= t:
                reset += timedelta(weeks=1)
        elif self.q_period == "m":
            reset = day_of_month(reset, self.q_day)
            if reset.timestamp() <= t:
                reset = day_of_month(first_of_next_month(reset), self.q_day)
        else:
            return
        self.q_time = reset.timestamp()
        logging.debug("Will reset quota at %s", reset)

    def change_quota(self, allow_resume: bool = True):
        """Update quota, potentially pausing downloader"""
        if not self.have_quota and self.quota < 0.5:
            # Never set, use last period's size
            per = cfg.quota_period()
            sums = self.get_sums()
            if per == "d":
                self.left = sums[3]
            elif per == "w":
                self.left = sums[2]
            elif per == "m":
                self.left = sums[1]

        self.have_quota = bool(cfg.quota_size())
        if self.have_quota:
            quota = cfg.quota_size.get_float()
            if self.quota:
                # Quota change, recalculate amount left
                self.left = quota - (self.quota - self.left)
            else:
                # If previously no quota, self.left holds this period's usage
                self.left = quota - self.left
            self.quota = quota
        else:
            self.quota = self.left = 0
        self.update()
        self.next_reset()
        if self.left > 0.5 and allow_resume:
            self.resume()

    def get_quota(self):
        """If quota active, return check-function, hour, minute"""
        if self.have_quota:
            self.q_period = cfg.quota_period()[0].lower()
            self.q_day = 1
            self.q_hour = self.q_minute = 0
            # Pattern = <day#> <hh:mm>
            # The <hh:mm> part is optional, the <day> part can only be left out for a daily quota
            txt = cfg.quota_day().lower()
            if m := RE_DAY.search(txt):
                self.q_day = int(m.group(1))
            if m := RE_HHMM.search(txt):
                # Anything past the end of the day becomes the last minute of the day
                self.q_hour, self.q_minute = min((23, 59), (int(m.group(1)), min(59, int(m.group(2)))))
            # A daily quota has no reset day
            last_day = {"w": 7, "m": 31}.get(self.q_period, 1)
            self.q_day = min(last_day, max(1, self.q_day))
            self.change_quota(allow_resume=False)
            return quota_handler, self.q_hour, self.q_minute
        else:
            return None, 0, 0

    def set_status(self, status: bool, action: bool = True):
        """Disable/enable quota management"""
        self.quota_enabled = status
        if action and not status:
            self.resume()

    @staticmethod
    def resume():
        """Resume downloading"""
        if cfg.quota_resume() and sabnzbd.Downloader.paused:
            sabnzbd.Downloader.resume()


def quota_handler():
    """To be called from scheduler"""
    logging.debug("Checking quota")
    sabnzbd.BPSMeter.reset_quota()
