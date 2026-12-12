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

"""sabnzbd.savedsearches - saved searches & notifications (concept journey H).

The search tab can save a query with its filters under a unique title;
saved searches that carry the notify switch are re-checked in the
background every ``cfg.search_check_rate`` minutes (the scheduler runs
``check_saved_searches``). New hits are detected by ID, never by
position: Atimto returns the same search in a fluctuating order (live
proven), so a store remembers the seen ``filegroup_id``s and reports
only unknown IDs whose date is newer than the last check (plus a
2-day buffer). The first run of a saved search only records the
baseline - no notification. Opening a saved search in the UI resets
the seen list (``mark_seen`` with the current results), so the counter
restarts from what the user actually saw.

Storage mirrors the keyring: one JSON file, atomic via temp +
``os.replace``, in-process lock. No auto-download: saved searches only
inform (concept H); full automation stays with SABnzbd's RSS rules.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time

import sabnzbd
import sabnzbd.cfg as cfg

MAX_SEEN_IDS = 1000
"""Cap for the seen-ID list per saved search (the oldest entries roll off)."""

NEW_HITS_BUFFER_DAYS = 2
"""A hit counts as new when its date is newer than last check minus this buffer."""

STORE_NAME = "savedsearches.json"
"""Store file name inside the admin directory."""


class SavedSearches:
    """JSON store of saved searches with seen-ID bookkeeping."""

    def __init__(self, path: str = "") -> None:
        self._path = path
        self._lock = threading.Lock()

    @property
    def path(self) -> str:
        return self._path or os.path.join(cfg.admin_dir.get_path(), STORE_NAME)

    def entries(self) -> list[dict]:
        """All saved searches, in save order."""
        with self._lock:
            return self._read()

    def _read(self) -> list[dict]:
        try:
            with open(self.path, encoding="utf-8") as store_file:
                data = json.load(store_file)
        except (OSError, ValueError):
            return []
        if not isinstance(data, list):
            return []
        return [entry for entry in data if isinstance(entry, dict) and entry.get("title")]

    def _write(self, entries: list[dict]) -> None:
        path = self.path
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            fd, temp_path = tempfile.mkstemp(dir=os.path.dirname(path) or ".", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as store_file:
                    json.dump(entries, store_file, ensure_ascii=False)
                os.replace(temp_path, path)
            except OSError:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
                raise
            if not sabnzbd.WINDOWS:
                os.chmod(path, 0o600)
        except OSError as error:
            logging.warning("Cannot write the saved searches %s: %s", path, error)

    def get(self, title: str) -> dict | None:
        title = (title or "").strip()
        for entry in self._read():
            if entry["title"] == title:
                return entry
        return None

    def save(self, title: str, query: str = "", **filters) -> dict | None:
        """Save (or replace, titles are unique) one saved search."""
        title = (title or "").strip()
        if not title:
            return None
        entry = {
            "title": title,
            "query": (query or "").strip(),
            "media": str(filters.get("media") or ""),
            "min_size": str(filters.get("min_size") or ""),
            "max_age": str(filters.get("max_age") or ""),
            "hide_erotic": bool(filters.get("hide_erotic", True)),
            "notify": bool(filters.get("notify", False)),
            "seen": [],
            "last_check": 0,
        }
        with self._lock:
            entries = [existing for existing in self._read() if existing["title"] != title]
            entries.append(entry)
            self._write(entries)
        return entry

    def rename(self, title: str, new_title: str) -> bool:
        new_title = (new_title or "").strip()
        if not new_title:
            return False
        with self._lock:
            entries = self._read()
            target = None
            for entry in entries:
                if entry["title"] == title:
                    target = entry
            if target is None:
                return False
            # Titles stay unique: an entry that already carries the new
            # title is replaced by the renamed one.
            entries = [entry for entry in entries if entry["title"] != new_title or entry is target]
            target["title"] = new_title
            self._write(entries)
        return True

    def delete(self, title: str) -> None:
        with self._lock:
            entries = [entry for entry in self._read() if entry["title"] != (title or "").strip()]
            self._write(entries)

    def mark_seen(self, title: str, filegroup_ids: list) -> None:
        """Record the IDs the user has seen; restarts the new-hits counter."""
        ids = [str(filegroup_id) for filegroup_id in filegroup_ids if str(filegroup_id)]
        with self._lock:
            entries = self._read()
            for entry in entries:
                if entry["title"] == (title or "").strip():
                    entry["seen"] = ids[-MAX_SEEN_IDS:]
                    entry["last_check"] = int(time.time())
            self._write(entries)


SAVED_SEARCHES = SavedSearches()


def _passes_filters(entry: dict, result) -> bool:
    """Apply the saved search's filters to one result (same rules as the UI).

    Mirrors the client-side filter in glitter.search.js: media type, minimum
    size in MB, maximum age in days and the erotic hiding switch.
    """
    media = entry.get("media") or ""
    if media and result.media_type != media:
        return False
    try:
        min_size_mb = float(entry.get("min_size") or "")
    except ValueError:
        min_size_mb = 0.0
    if min_size_mb > 0 and result.size < min_size_mb * 1024 * 1024:
        return False
    try:
        max_age_days = float(entry.get("max_age") or "")
    except ValueError:
        max_age_days = 0.0
    if max_age_days > 0 and result.age_ts and result.age_ts < time.time() - max_age_days * 86400:
        return False
    if entry.get("hide_erotic", True) and result.erotic:
        return False
    return True


def check_saved_searches() -> int:
    """Background check of all notifying saved searches (Journey H).

    Runs strictly one search after another (the scheduler task is a plain
    thread, and Atimto's rate limits prefer that). Returns the number of
    searches that reported new hits. Failures are logged and skipped -
    one broken indexer never blocks the others, and a failed search does
    not move ``last_check``.

    Only Atimto indexers are queried: new hits are filegroup IDs, which
    nothing else provides, and a Newznab answer would mask an Atimto outage.
    Each entry is re-read under the lock before it is written back, so a
    search that took 30 seconds cannot clobber saves, deletes, renames or
    ``mark_seen`` from the UI in the meantime.
    """
    from sabnzbd import nzbsearch
    from sabnzbd.notifier import send_notification

    notified = 0
    for entry in SAVED_SEARCHES.entries():
        if not entry.get("notify"):
            continue
        title = entry["title"]
        query = entry.get("query", "")
        try:
            indexers = [
                nzbsearch.indexer_from_config(indexer_conf)
                for indexer_conf in sabnzbd.config.get_indexers().values()
                if indexer_conf.enable() and indexer_conf.kind() == "atimto"
            ]
            # Defensive second gate, mirroring NzbIndexerSearch: only Atimto
            # instances produce filegroup IDs.
            indexers = [indexer for indexer in indexers if getattr(indexer, "kind", "newznab") == "atimto"]
            results = []
            succeeded = False
            for indexer in indexers:
                try:
                    indexer_results, _reported_total = indexer.search(query, ())
                except Exception as error:  # noqa: BLE001 - one indexer must not block the rest
                    logging.warning("Saved search %s: indexer %s failed: %s", title, indexer.name, error)
                    continue
                if getattr(indexer, "fallback", False):
                    # Atimto went down and binsearch answered instead: those
                    # results carry no filegroup IDs, so this is a failure.
                    continue
                results.extend(result for result in indexer_results if result.filegroup_id is not None)
                succeeded = True
            if not succeeded:
                continue

            # Only Atimto results count; apply the saved filters (concept H)
            results = [result for result in results if _passes_filters(entry, result)]

            seen = [str(seen_id) for seen_id in entry.get("seen", [])]
            seen_set = set(seen)
            cutoff = (entry.get("last_check") or 0) - NEW_HITS_BUFFER_DAYS * 86400
            new_ids = []
            for result in results:
                result_id = str(result.filegroup_id)
                if result_id in seen_set:
                    continue
                if result.age_ts and cutoff and result.age_ts < cutoff:
                    continue  # older than the buffer: not "new"
                new_ids.append(result_id)
                seen_set.add(result_id)

            if not seen and not entry.get("last_check"):
                # First run: record the baseline, stay quiet
                new_seen = [str(result.filegroup_id) for result in results][-MAX_SEEN_IDS:]
                new_last_check = int(time.time())
            else:
                if new_ids:
                    notified += 1
                    send_notification(
                        title,  # the user's own title, never run through gettext
                        T("%s new hit(s) for saved search") % len(new_ids),
                        "newhits",
                    )
                # Keep insertion order (oldest first) so the cap rolls off
                # the oldest IDs, not the lexicographically smallest ones.
                new_seen = (seen + new_ids)[-MAX_SEEN_IDS:]
                new_last_check = int(time.time())

            # Persist onto a fresh read under the lock: the entry may have
            # been renamed, deleted or re-filtered while we searched.
            with SAVED_SEARCHES._lock:
                fresh_entries = SAVED_SEARCHES._read()
                for fresh_entry in fresh_entries:
                    if fresh_entry["title"] == title:
                        fresh_entry["seen"] = new_seen
                        fresh_entry["last_check"] = new_last_check
                SAVED_SEARCHES._write(fresh_entries)

        except Exception as error:  # noqa: BLE001 - a broken saved search must not kill the run
            logging.warning("Saved search check failed for %s: %s", title, error)
    return notified