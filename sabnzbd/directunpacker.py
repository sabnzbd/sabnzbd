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
sabnzbd.directunpacker
"""

import os
import re
import time
import threading
import logging
from typing import Iterator, Optional

import rars

import sabnzbd
import sabnzbd.cfg as cfg
from sabnzbd.encoding import unicode_nfc_normalize
from sabnzbd.misc import int_conv, format_time_string
from sabnzbd.filesystem import remove_all, remove_file, get_basename, get_filename
from sabnzbd.nzb import NzbFile, NzbObject
from sabnzbd.decorators import synchronized
from sabnzbd.newsunpack import add_time_left
from sabnzbd.postproc import prepare_extraction_path
from sabnzbd.utils.diskspeed import diskspeedmeasure

# Need a lock to make sure start and stop is handled correctly
# Otherwise we could stop while the thread was still starting
START_STOP_LOCK = threading.RLock()

ACTIVE_UNPACKERS = []

RAR_NR = re.compile(r"(.*?)(\.part(\d*).rar|\.r(\d*))$", re.IGNORECASE)


class DirectUnpackAborted(Exception):
    pass


class DirectUnpacker(threading.Thread):
    def __init__(self, nzo: NzbObject):
        super().__init__()

        self.nzo: NzbObject = nzo
        self.cancellation: Optional[rars.CancellationToken] = None
        self.killed: bool = False
        self.taken_over: bool = False
        self.next_file_lock = threading.Condition(threading.RLock())

        self.rarfile_nzf: Optional[NzbFile] = None
        self.cur_setname: Optional[str] = None
        self.cur_volume: int = 0
        self.total_volumes: dict[str, int] = {}
        self.unpack_time: float = 0.0
        self.start_time: float = 0.0

        # The first volume of each set that was unpacked completely, with the files it gave
        self.finished_sets: list[tuple[NzbFile, list[str]]] = []
        self.next_sets: list[str] = []

        # Files written to disk, by set and volume number
        self.finished_volumes: dict[tuple[str, int], NzbFile] = {}
        for nzf in nzo.finished_files:
            setname, vol = analyze_rar_filename(nzf.filename)
            if setname and nzf.assembled:
                self.finished_volumes[setname, vol] = nzf

        nzo.direct_unpacker = self

    def reset_active(self):
        self.cancellation = None
        self.cur_setname = None
        self.cur_volume = 0
        self.rarfile_nzf = None

    @property
    def has_work(self) -> bool:
        """Whether it is still unpacking or has unpacked a set"""
        return bool((self.is_alive() and not self.killed) or self.finished_sets)

    def check_requirements(self):
        if (
            not cfg.direct_unpack()
            or self.killed
            or self.nzo.first_articles
            or not self.nzo.unpack
            or self.nzo.bad_articles
        ):
            return False
        return True

    def set_volumes_for_nzo(self):
        """Loop over all files to detect the names"""
        logging.debug("Parsing setname and volume information for %s" % self.nzo.final_name)
        none_counter = 0
        found_counter = 0
        for nzf in self.nzo.files + self.nzo.finished_files:
            setname, vol = analyze_rar_filename(nzf.filename)
            # We matched?
            if setname:
                found_counter += 1
                if setname not in self.total_volumes:
                    self.total_volumes[setname] = 0
                self.total_volumes[setname] = max(self.total_volumes[setname], vol)
            else:
                none_counter += 1

        # Too much not found? Obfuscated, ignore results
        if none_counter > found_counter:
            self.total_volumes = {}

    @synchronized(START_STOP_LOCK)
    def add(self, nzf: NzbFile):
        """Add jobs and start instance of DirectUnpack"""
        setname, vol = analyze_rar_filename(nzf.filename)
        # Not named as a volume of any set
        if not setname:
            return

        with self.next_file_lock:
            self.finished_volumes[setname, vol] = nzf

        if not cfg.direct_unpack_tested():
            test_disk_performance()

        # Stop if something is wrong or we shouldn't start yet
        if not self.check_requirements():
            return

        # Is this the first set?
        if not self.cur_setname:
            self.set_volumes_for_nzo()
            self.cur_setname = setname

        # Are we doing this set?
        if self.cur_setname == setname:
            logging.debug("DirectUnpack queued %s for %s", nzf.filename, self.cur_setname)
            # Is this the first one of the first set?
            if not self.is_alive() and not self.killed and self.have_next_volume():
                # Too many runners already?
                if len(ACTIVE_UNPACKERS) >= cfg.direct_unpack_threads():
                    logging.info("Too many DirectUnpackers currently to start %s", self.cur_setname)
                    return
                ACTIVE_UNPACKERS.append(self)
                self.start()
        elif setname not in self.next_sets:
            # Need to store this for the future, only once per set!
            self.next_sets.append(setname)

        # Wake up the thread to see if this is good to go
        with self.next_file_lock:
            self.next_file_lock.notify()

    def run(self):
        written: list[str] = []
        while self.unpack_set(written):
            with self.next_file_lock:
                logging.debug("Direct Unpack for %s waiting for more sets", self.nzo.final_name)
                self.next_file_lock.wait_for(lambda: self.nzo.removed_from_queue or self.next_sets or self.killed)

            logging.debug(
                "Direct Unpack for %s continuing: killed=%s, next_sets=%s",
                self.nzo.final_name,
                self.killed,
                self.next_sets,
            )
            with START_STOP_LOCK:
                if self.killed or not self.next_sets:
                    break
                next_setname = self.next_sets.pop(0)
                self.reset_active()
                self.cur_setname = next_setname
            # Wait for the 1st volume to appear
            self.wait_for_next_volume()

        with START_STOP_LOCK:
            if self.killed:
                self.clean_up(written)
            # Set the thread to killed so it never gets restarted by accident
            self.killed = True
            self.reset_active()
            if self in ACTIVE_UNPACKERS:
                ACTIVE_UNPACKERS.remove(self)
            logging.debug("Closing DirectUnpack for %s", self.nzo.final_name)

    def unpack_set(self, written: list[str]) -> bool:
        """Extract the current set, pulling each volume in as it is assembled"""
        with START_STOP_LOCK:
            if self.killed:
                return False
            try:
                extraction_path, _, _, one_folder, _ = prepare_extraction_path(self.nzo)
            except Exception:
                self.abort()
                return False
            self.rarfile_nzf = self.have_next_volume()
            if not self.rarfile_nzf:
                return False
            first_volume = os.path.join(self.nzo.download_path, self.rarfile_nzf.filename)
            self.cur_volume = 1
            cancellation = rars.CancellationToken()
            self.cancellation = cancellation
            if self not in ACTIVE_UNPACKERS:
                ACTIVE_UNPACKERS.append(self)
            password = self.nzo.correct_password or self.nzo.password or None

        setname = self.cur_setname
        logging.info("DirectUnpacked volume %s for %s", self.cur_volume, setname)
        self.start_time = time.time()
        try:
            with rars.RarFile(first_volume, password=password, cancellation=cancellation) as rarfile:
                set_written = rarfile.extractall(
                    extraction_path,
                    password=password,
                    overwrite=bool(cfg.overwrite_files()) or "rename",
                    cancellation=cancellation,
                    volumes=self.next_volumes(),
                    restore_times=not cfg.ignore_unrar_dates(),
                    restore_modes=False,
                    in_place=True,
                    flatten=bool(one_folder or cfg.flat_unpack()),
                )
        except Exception as error:
            self.unpack_time += time.time() - self.start_time
            written.extend(os.fspath(path) for path in getattr(error, "written", None) or [])
            if not self.killed:
                logging.info("Error in DirectUnpack of %s: %r", setname, error)
                self.abort()
            return False
        self.unpack_time += time.time() - self.start_time
        set_written = [os.fspath(path) for path in set_written]
        written.extend(set_written)

        with START_STOP_LOCK:
            if self in ACTIVE_UNPACKERS:
                ACTIVE_UNPACKERS.remove(self)
            if self.killed:
                return False
            self.finished_sets.append((self.rarfile_nzf, set_written))

        # Take note of the correct password
        if self.nzo.password and not self.nzo.correct_password:
            self.nzo.correct_password = self.nzo.password

        logging.info("DirectUnpack completed for %s", setname)
        self.nzo.set_action_line(T("Direct Unpack"), T("Completed"))

        msg = T("Unpacked %s files/folders in %s") % (len(set_written), format_time_string(self.unpack_time))
        msg = "%s - %s" % (T("Direct Unpack"), msg)
        self.nzo.set_unpack_info("Unpack", msg, setname)
        return True

    def next_volumes(self) -> Iterator[str]:
        """The volumes after the first, each yielded once it is assembled, for rars to pull as it reaches them"""
        while True:
            # Stop after the last volume of the set
            if self.total_volumes.get(self.cur_setname, 0) == self.cur_volume:
                return
            self.unpack_time += time.time() - self.start_time
            self.nzo.set_action_line(T("Direct Unpack"), self.get_formatted_stats(include_time_left=True))
            self.wait_for_next_volume()
            self.start_time = time.time()
            with START_STOP_LOCK:
                if self.killed:
                    raise DirectUnpackAborted
                if not (nzf := self.have_next_volume()):
                    logging.info("DirectUnpack has no volume %s for %s", self.cur_volume + 1, self.cur_setname)
                    return
                path = os.path.join(self.nzo.download_path, nzf.filename)
                self.cur_volume += 1
            logging.info("DirectUnpacked volume %s for %s", self.cur_volume, self.cur_setname)
            yield path

    def have_next_volume(self):
        """Check if next volume of set is available and still there,
        post-processing could have moved it away
        """
        with self.next_file_lock:
            nzf = self.finished_volumes.get((self.cur_setname, self.cur_volume + 1))
        if nzf and os.path.exists(os.path.join(self.nzo.download_path, nzf.filename)):
            return nzf
        return False

    def wait_for_next_volume(self):
        """Wait for the correct volume to appear but stop if it was killed
        or the NZB is in post-processing and no new files will be downloaded.
        """
        with self.next_file_lock:
            self.next_file_lock.wait_for(lambda: self.have_next_volume() or self.killed or self.nzo.pp_active)

    def wait(self):
        """Wait until it is finished, aborting it if it seems stuck.
        It reads the volumes straight from the download folder, so it has to be done before
        post-processing starts renaming, moving or removing any of the job's files.
        """
        wait_count = 0
        last_stats = self.get_formatted_stats()
        while self.is_alive():
            logging.debug("DirectUnpacker still alive for %s: %s", self.nzo.final_name, last_stats)

            # Bump the file-lock in case it's stuck
            with self.next_file_lock:
                self.next_file_lock.notify()

            # Returns as soon as it is done
            self.join(timeout=2)

            # Did something change? Might be stuck
            if last_stats == self.get_formatted_stats():
                wait_count += 1
                if wait_count > 60:
                    # We abort after 2 minutes of no changes
                    self.abort()
            else:
                wait_count = 0
            last_stats = self.get_formatted_stats()

    @synchronized(START_STOP_LOCK)
    def take_finished_set(self, first_volume: str) -> Optional[list[str]]:
        """Hand over the files unpacked from the set that starts with this volume, None if it did not finish"""
        first_volume = unicode_nfc_normalize(get_filename(first_volume))
        for index, (nzf, files) in enumerate(self.finished_sets):
            if unicode_nfc_normalize(get_filename(nzf.filename)) == first_volume:
                del self.finished_sets[index]
                return files
        return None

    @synchronized(START_STOP_LOCK)
    def take_over(self):
        """The extraction folder is up to post-processing from here on, so nothing in it is deleted anymore"""
        self.taken_over = True

    def abort(self):
        """Abort running extraction and delete what was written, unless post-processing took over"""
        with START_STOP_LOCK:
            if self.taken_over:
                return
            if not self.cur_setname:
                # Not running, only what it finished can be left
                if self.finished_sets:
                    self.clean_up([path for _nzf, files in self.finished_sets for path in files])
                return
            if self.killed:
                return
            logging.info("Aborting DirectUnpack for %s", self.cur_setname)
            self.killed = True
            if self.cancellation:
                self.cancellation.cancel()
            if not self.is_alive():
                return

        # Wake up the thread
        with self.next_file_lock:
            self.next_file_lock.notify()

        if threading.current_thread() is not self:
            self.join(timeout=5)

    def clean_up(self, written: list[str]):
        """Delete what was extracted"""
        # No new sets
        self.next_sets = []
        self.finished_sets = []

        # Remove files
        if self.nzo.unpack_dir_info:
            extraction_path, _, _, one_folder, _ = self.nzo.unpack_dir_info
            # In case of flat-unpack we need to remove the files manually
            if one_folder:
                for path in written:
                    if os.path.islink(path) or os.path.isfile(path):
                        try:
                            remove_file(path)
                        except OSError:
                            logging.info("Failed to remove %s after aborting", path, exc_info=True)
            else:
                # We can just remove the whole path
                try:
                    remove_all(extraction_path, recursive=True)
                except OSError:
                    logging.info("Failed to remove %s after aborting", extraction_path, exc_info=True)
            # Remove dir-info
            self.nzo.unpack_dir_info = None

        # Reset settings
        self.reset_active()

    @property
    def progress(self) -> Optional[str]:
        """Volumes done of the current set, None when there is none"""
        if self.cancellation:
            return self.get_formatted_stats()
        return None

    def get_formatted_stats(self, include_time_left: bool = False) -> str:
        """Get percentage or number of rar's done"""
        if self.cur_setname and self.cur_setname in self.total_volumes:
            # This won't work on obfuscated posts
            if self.total_volumes[self.cur_setname] >= self.cur_volume and self.cur_volume:
                formatted_stats = "%02d/%02d" % (self.cur_volume, self.total_volumes[self.cur_setname])
                if include_time_left:
                    formatted_stats += add_time_left(
                        (self.cur_volume / self.total_volumes[self.cur_setname]) * 100, time_used=self.unpack_time
                    )
                return formatted_stats
        return str(self.cur_volume)


def analyze_rar_filename(filename):
    """Extract volume number and setname from rar-filenames
    Both ".part01.rar" and ".r01"
    The filename can name a sub-directory of the job, the setname is always just the name so
    it matches what rar_unpack() derives from the path on disk with setname_from_path()
    """
    filename = get_filename(filename)
    if m := RAR_NR.search(filename):
        if m.group(4):
            # Special since starts with ".rar", ".r00"
            return m.group(1), int_conv(m.group(4)) + 2
        return m.group(1), int_conv(m.group(3))
    else:
        # Detect if first of "rxx" set
        if filename.endswith(".rar"):
            return get_basename(filename), 1
    return None, None


def abort_all():
    """Abort all running DirectUnpackers"""
    logging.info("Aborting all DirectUnpackers")
    for direct_unpacker in ACTIVE_UNPACKERS.copy():
        direct_unpacker.abort()


def test_disk_performance():
    """Test the incomplete-dir performance and enable
    Direct Unpack if good enough (> 100MB/s)
    """
    if diskspeedmeasure(sabnzbd.cfg.download_dir.get_path()) > 100:
        cfg.direct_unpack.set(True)
        logging.warning(
            T("Direct Unpack was automatically enabled.")
            + " "
            + T(
                "Jobs will start unpacking during the downloading to reduce post-processing time. Only works for jobs that do not need repair."
            )
        )
    else:
        logging.info("Direct Unpack was not enabled, incomplete folder disk speed below 100MB/s")
    cfg.direct_unpack_tested.set(True)
    sabnzbd.config.save_config()
