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

"""sabnzbd.keyring - the saved-passwords store (File-First concept E4).

Verified passwords live in one JSON file (UTF-8, atomic via temp file +
``os.replace``, in-process lock, restrictive permissions on POSIX), most
recently used first, capped at ``MAX_PASSWORDS`` for the sum of both
sources. The legacy plain-text ``password_file`` (one password per line) is
read-only from here: the UI consolidates both sources into a single
"saved passwords" list; deletion happens in that list.

Only verified passwords are learned (after a successful unpack, in
newsunpack) - a candidate that never worked never reaches the keyring.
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

MAX_PASSWORDS = 30
"""Cap for the sum of keyring + password-file entries (concept E4, misc.py warning)."""

KEYRING_NAME = "passwords.json"
"""Keyring file name inside the admin directory."""


class PasswordKeyring:
    """MRU store of verified passwords in a JSON file."""

    def __init__(self, path: str = "") -> None:
        self._path = path
        self._lock = threading.Lock()

    @property
    def path(self) -> str:
        return self._path or os.path.join(cfg.admin_dir.get_path(), KEYRING_NAME)

    def entries(self) -> list[dict]:
        """All stored entries, most recently used first."""
        with self._lock:
            return self._read()

    def _read(self) -> list[dict]:
        try:
            with open(self.path, encoding="utf-8") as keyring_file:
                data = json.load(keyring_file)
        except (OSError, ValueError):
            return []
        if not isinstance(data, list):
            return []
        entries = [entry for entry in data if isinstance(entry, dict) and entry.get("password")]
        return entries[:MAX_PASSWORDS]

    def _write(self, entries: list[dict]) -> None:
        path = self.path
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            fd, temp_path = tempfile.mkstemp(dir=os.path.dirname(path) or ".", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as temp_file:
                    json.dump(entries, temp_file, ensure_ascii=False)
                os.replace(temp_path, path)
            except OSError:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
                raise
            if not sabnzbd.WINDOWS:
                os.chmod(path, 0o600)
        except OSError as error:
            logging.warning("Cannot write the password keyring %s: %s", path, error)

    def learn(self, password: str, source: str = "learned") -> None:
        """Record a verified password: MRU, deduplicated, capped."""
        password = (password or "").strip()
        if not password:
            return
        with self._lock:
            entries = [entry for entry in self._read() if entry.get("password") != password]
            entries.insert(0, {"password": password, "source": source, "used": int(time.time())})
            self._write(entries[:MAX_PASSWORDS])

    def delete(self, password: str) -> None:
        """Remove one password from the list (deletion goes through the UI list)."""
        with self._lock:
            entries = [entry for entry in self._read() if entry.get("password") != password]
            self._write(entries)

    def passwords(self) -> list[str]:
        """The stored passwords, most recently used first."""
        return [entry["password"] for entry in self.entries()]


KEYRING = PasswordKeyring()


def saved_passwords() -> list[dict]:
    """One "saved passwords" list from both sources (concept E4).

    The keyring (verified, MRU) first, then the legacy password file
    (read-only, one password per line). The sum stays under MAX_PASSWORDS.
    """
    entries = KEYRING.entries()
    seen = {entry["password"] for entry in entries}
    password_file = cfg.password_file.get_path()
    if password_file:
        try:
            with open(password_file, encoding="utf-8") as pw_file:
                for line in pw_file:
                    password = line.strip("\r\n ")
                    if password and password not in seen:
                        seen.add(password)
                        entries.append({"password": password, "source": "file", "used": 0})
        except OSError:
            logging.debug("Cannot read the password file %s", password_file)
    return entries[:MAX_PASSWORDS]
