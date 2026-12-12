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
tests.test_savedsearches - saved searches & notifications (concept journey H)
"""

import builtins
import time
from types import SimpleNamespace

import pytest

import sabnzbd
import sabnzbd.nzbsearch as nzbsearch
import sabnzbd.savedsearches as savedsearches


@pytest.fixture
def store(tmp_path):
    return savedsearches.SavedSearches(str(tmp_path / "savedsearches.json"))


class TestSavedSearchesStore:
    def test_save_replaces_same_title(self, store):
        entry = store.save("Linux", "linux", media="software", notify=True)
        assert entry["title"] == "Linux"
        assert entry["query"] == "linux"
        assert entry["media"] == "software"
        assert entry["notify"] is True
        assert entry["seen"] == []
        assert entry["last_check"] == 0

        # Titles are unique: saving again replaces the entry
        store.save("Linux", "linux iso", notify=False)
        entries = store.entries()
        assert len(entries) == 1
        assert entries[0]["query"] == "linux iso"
        assert entries[0]["notify"] is False

    def test_empty_title_is_rejected(self, store):
        assert store.save("   ", "linux") is None
        assert store.entries() == []

    def test_rename_and_delete(self, store):
        store.save("Linux", "linux")
        assert store.rename("Linux", "Tux") is True
        assert store.entries()[0]["title"] == "Tux"
        assert store.rename("Tux", "") is False  # empty new title
        assert store.rename("Nope", "X") is False  # unknown title
        store.delete("Tux")
        assert store.entries() == []

    def test_mark_seen_restarts_counter(self, store):
        store.save("Linux", "linux")
        store.mark_seen("Linux", [3, 1, 2])
        entry = store.entries()[0]
        assert entry["seen"] == ["3", "1", "2"]  # order preserved, stringified
        assert entry["last_check"] > 0

    def test_seen_list_is_capped(self, store):
        store.save("Linux", "linux")
        store.mark_seen("Linux", list(range(savedsearches.MAX_SEEN_IDS + 50)))
        assert len(store.entries()[0]["seen"]) == savedsearches.MAX_SEEN_IDS


class _FakeResult:
    def __init__(self, filegroup_id, age_ts, media_type="", size=0, erotic=False):
        self.filegroup_id = filegroup_id
        self.age_ts = age_ts
        self.media_type = media_type
        self.size = size
        self.erotic = erotic


class _FakeIndexer:
    name = "fake"
    kind = "atimto"
    fallback = False

    def __init__(self, batches):
        self.batches = list(batches)
        self.calls = 0

    def search(self, query, category_ids=()):
        self.calls += 1
        return self.batches.pop(0) if self.batches else ([], None)


@pytest.fixture
def checker(monkeypatch, store):
    """check_saved_searches against a fake indexer + recorded notifications."""
    monkeypatch.setattr(builtins, "T", lambda text: text, raising=False)
    monkeypatch.setattr(sabnzbd.savedsearches, "SAVED_SEARCHES", store)
    monkeypatch.setattr(
        sabnzbd.config,
        "get_indexers",
        lambda: {"fake": SimpleNamespace(enable=lambda: True, kind=lambda: "atimto")},
    )
    notifications = []
    monkeypatch.setattr(
        sabnzbd.notifier,
        "send_notification",
        lambda title, msg, notification_type, **kwargs: notifications.append((title, msg, notification_type)),
    )
    return store, notifications


def _set_indexer(monkeypatch, indexer):
    monkeypatch.setattr(nzbsearch, "indexer_from_config", lambda conf: indexer)


class TestCheckSavedSearches:
    def test_first_run_records_baseline_silently(self, checker, monkeypatch):
        store, notifications = checker
        now = int(time.time())
        store.save("Linux", "linux", notify=True)
        indexer = _FakeIndexer([([_FakeResult(1, now), _FakeResult(2, now)], 2)])
        _set_indexer(monkeypatch, indexer)

        assert savedsearches.check_saved_searches() == 0
        entry = store.entries()[0]
        assert entry["seen"] == ["1", "2"]  # baseline recorded
        assert entry["last_check"] >= now
        assert notifications == []  # quiet on the first run

    def test_unseen_new_id_notifies(self, checker, monkeypatch):
        store, notifications = checker
        now = int(time.time())
        store.save("Linux", "linux", notify=True)
        store.mark_seen("Linux", [1])  # also sets last_check = now
        indexer = _FakeIndexer([([_FakeResult(1, now), _FakeResult(3, now)], 2)])
        _set_indexer(monkeypatch, indexer)

        assert savedsearches.check_saved_searches() == 1
        assert notifications == [("Linux", "1 new hit(s) for saved search", "newhits")]
        assert store.entries()[0]["seen"][-1] == "3"

    def test_old_ids_do_not_notify(self, checker, monkeypatch):
        store, notifications = checker
        now = int(time.time())
        store.save("Linux", "linux", notify=True)
        store.mark_seen("Linux", [1])
        old = now - (savedsearches.NEW_HITS_BUFFER_DAYS + 1) * 86400
        indexer = _FakeIndexer([([_FakeResult(1, now), _FakeResult(9, old)], 2)])
        _set_indexer(monkeypatch, indexer)

        # 9 is unknown but older than the buffer -> not "new"
        assert savedsearches.check_saved_searches() == 0
        assert notifications == []

    def test_notify_off_is_skipped(self, checker, monkeypatch):
        store, notifications = checker
        store.save("Linux", "linux", notify=False)
        indexer = _FakeIndexer([([_FakeResult(1, int(time.time()))], 1)])
        _set_indexer(monkeypatch, indexer)

        assert savedsearches.check_saved_searches() == 0
        assert indexer.calls == 0  # never searched
        assert notifications == []

    def test_failing_indexer_does_not_move_last_check(self, checker, monkeypatch):
        store, notifications = checker
        now = int(time.time())
        store.save("Linux", "linux", notify=True)

        class BrokenIndexer:
            name = "broken"

            def search(self, query, category_ids=()):
                raise RuntimeError("boom")

        _set_indexer(monkeypatch, BrokenIndexer())
        assert savedsearches.check_saved_searches() == 0
        entry = store.entries()[0]
        assert entry["last_check"] == 0  # untouched
        assert entry["seen"] == []

    def test_id_based_not_position_based(self, checker, monkeypatch):
        # Atimto fluctuates order: position counting would miss id 3 entirely
        store, notifications = checker
        now = int(time.time())
        store.save("Linux", "linux", notify=True)
        store.mark_seen("Linux", [2, 1])
        indexer = _FakeIndexer([([_FakeResult(3, now), _FakeResult(2, now), _FakeResult(1, now)], 3)])
        _set_indexer(monkeypatch, indexer)

        assert savedsearches.check_saved_searches() == 1
        assert notifications == [("Linux", "1 new hit(s) for saved search", "newhits")]

    def test_rename_to_existing_title_replaces_it(self, store):
        store.save("Linux", "linux")
        store.save("Tux", "tux")
        assert store.rename("Linux", "Tux") is True
        entries = store.entries()
        assert len(entries) == 1
        assert entries[0]["title"] == "Tux"
        assert entries[0]["query"] == "linux"

    def test_fallback_indexer_counts_as_failure(self, checker, monkeypatch):
        # Atimto down + binsearch answer = failure, not "0 new hits, all fine"
        store, notifications = checker
        now = int(time.time())
        store.save("Linux", "linux", notify=True)
        store.mark_seen("Linux", [1])

        class FallbackIndexer(_FakeIndexer):
            fallback = True

        indexer = FallbackIndexer([([_FakeResult(3, now)], 1)])
        _set_indexer(monkeypatch, indexer)
        assert savedsearches.check_saved_searches() == 0
        assert store.entries()[0]["last_check"] > 0  # mark_seen's value, not moved
        assert notifications == []

    def test_newznab_indexer_is_not_queried(self, checker, monkeypatch):
        # Only Atimto provides filegroup IDs; a Newznab indexer must not
        # consume quota nor mask an Atimto outage
        store, notifications = checker
        now = int(time.time())
        store.save("Linux", "linux", notify=True)
        store.mark_seen("Linux", [1])

        class NewznabIndexer(_FakeIndexer):
            kind = "newznab"

        indexer = NewznabIndexer([([_FakeResult(3, now)], 1)])
        _set_indexer(monkeypatch, indexer)
        assert savedsearches.check_saved_searches() == 0
        assert indexer.calls == 0
        assert notifications == []

    def test_saved_filters_are_applied(self, checker, monkeypatch):
        # media, min_size, max_age and hide_erotic must all be honoured
        store, notifications = checker
        now = int(time.time())
        store.save(
            "Linux",
            "linux",
            notify=True,
            media="video",
            min_size="1000",
            max_age="30",
            hide_erotic=True,
        )
        store.mark_seen("Linux", [1])
        results = [
            _FakeResult(2, now, media_type="video", size=2048 * 1024 * 1024),  # passes
            _FakeResult(3, now, media_type="audio", size=2048 * 1024 * 1024),  # wrong media
            _FakeResult(4, now, media_type="video", size=1024),  # too small
            _FakeResult(5, now, media_type="video", size=2048 * 1024 * 1024, erotic=True),  # erotic
            _FakeResult(6, now - 60 * 86400, media_type="video", size=2048 * 1024 * 1024),  # too old
        ]
        _set_indexer(monkeypatch, _FakeIndexer([(results, len(results))]))

        assert savedsearches.check_saved_searches() == 1
        assert notifications == [("Linux", "1 new hit(s) for saved search", "newhits")]
        assert store.entries()[0]["seen"][-1] == "2"

    def test_check_does_not_clobber_concurrent_changes(self, checker, monkeypatch, store):
        # The UI may save/delete/rename while the (slow) search runs
        store, notifications = checker
        now = int(time.time())
        store.save("Linux", "linux", notify=True)
        store.mark_seen("Linux", [1])

        class EditingIndexer(_FakeIndexer):
            def search(self, query, category_ids=()):
                result = super().search(query, category_ids)
                store.save("Fresh", "fresh", notify=False)  # mid-search save
                return result

        indexer = EditingIndexer([([_FakeResult(3, now)], 1)])
        _set_indexer(monkeypatch, indexer)

        assert savedsearches.check_saved_searches() == 1
        titles = [entry["title"] for entry in store.entries()]
        assert "Fresh" in titles  # the mid-search save survived
        assert store.entries()[titles.index("Linux")]["seen"][-1] == "3"

    def test_seen_cap_keeps_the_newest_ids(self, checker, monkeypatch):
        # Insertion order, not lexicographic order: "10000" must not push
        # out "9000" just because it sorts first as a string
        store, notifications = checker
        now = int(time.time())
        store.save("Linux", "linux", notify=True)
        store.mark_seen("Linux", [9000, 9001, 9002])
        store.entries()[0]["seen"] = ["9000", "9001", "9002"]
        indexer = _FakeIndexer(
            [
                (
                    [_FakeResult(9000, now), _FakeResult(9001, now), _FakeResult(9002, now), _FakeResult(10000, now)],
                    4,
                )
            ]
        )
        _set_indexer(monkeypatch, indexer)

        assert savedsearches.check_saved_searches() == 1
        seen = store.entries()[0]["seen"]
        assert seen == ["9000", "9001", "9002", "10000"]  # new ID appended, order kept