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
sabnzbd.nzb.object - NzbObject class for representing NZB download jobs
"""

import os
import time
import logging
import datetime
import threading
import difflib
import itertools
from typing import Literal, Optional, TypedDict, BinaryIO
from collections import deque

import rars

# SABnzbd modules
import sabnzbd
from sabnzbd.nzb.article import TryList, Article
from sabnzbd.nzb.file import NzbFile
from sabnzbd.constants import (
    GIGI,
    ATTRIB_FILE,
    JOB_ADMIN,
    NZO_INFO_FROM_META,
    REPAIR_PRIORITY,
    FORCE_PRIORITY,
    HIGH_PRIORITY,
    NORMAL_PRIORITY,
    LOW_PRIORITY,
    DEFAULT_PRIORITY,
    PAUSED_PRIORITY,
    STOP_PRIORITY,
    RENAMES_FILE,
    MAX_BAD_ARTICLES,
    PROSPECTIVE_ADD_INTERVAL,
    Status,
    DuplicateStatus,
    NZO_FILE,
    ONDISK_FILE,
)
from sabnzbd.misc import (
    to_units,
    cat_to_opts,
    cat_convert,
    int_conv,
    format_time_string,
    calc_age,
    caller_name,
    opts_to_pp,
    pp_to_opts,
    duplicate_warning,
    scan_password,
)
from sabnzbd.filesystem import (
    sanitize_foldername,
    sanitize_filename,
    get_unique_dir,
    get_admin_path,
    remove_all,
    set_permissions,
    long_path,
    fix_unix_encoding,
    get_filename,
    get_unique_filename,
    renamer,
    make_script_path,
    listdir_full,
    is_valid_script,
    has_unwanted_extension,
    create_all_dirs,
    get_basename,
    backup_exists,
    save_data,
    load_data,
    save_compressed,
    backup_nzb,
    remove_data,
    get_ext,
    create_work_name,
    points_outside,
    points_into_admin_dir,
    same_directory,
    RAR_RE,
)
from sabnzbd.par2file import (
    FilePar2Info,
    has_par2_in_filename,
    analyse_par2,
    parse_par2_file,
    is_par2_file,
    match_par2_blocks,
    par2_block_matches,
    uncovered_blocks,
)
from sabnzbd.decorators import synchronized
import sabnzbd.config as config
import sabnzbd.cfg as cfg
from sabnzbd.downloader import Server
from sabnzbd.deobfuscate_filenames import is_probably_obfuscated

# Fixed types for the bad-article counter keys
BadArticleType = Literal["bad_articles", "missing_articles", "duplicate_articles"]


class NzoInfo(TypedDict, total=False):
    """Metadata accumulated during download and post-processing of an NZB job.
    All fields are optional — they are set incrementally as information becomes available.
    """

    # Set from HTTP response headers (urlgrabber) or NZB <meta> tags
    more_info: str
    propername: str
    episodename: str
    year: str
    failure: str
    details: str
    password: str
    # RSS feed source name
    RSS: str
    # Download duration in seconds (set on completion)
    download_time: int
    # Article quality counters (incremented during download)
    bad_articles: int
    missing_articles: int
    duplicate_articles: int


class NzbEmpty(Exception):
    pass


class NzbRejected(Exception):
    pass


class NzbPreQueueRejected(Exception):
    pass


class NzbRejectToHistory(Exception):
    def __init__(self, nzo, fail_msg):
        self.nzo: NzbObject = nzo
        self.nzo.fail_msg = fail_msg
        super().__init__()


NzbObjectSaver = (
    "filename",
    "work_name",
    "final_name",
    "bytes",
    "bytes_downloaded",
    "bytes_tried",
    "bytes_missing",
    "bytes_par2",
    "repair",
    "unpack",
    "delete",
    "script",
    "cat",
    "url",
    "groups",
    "avg_date",
    "propagation_delay",
    "md5of16k",
    "extrapars",
    "par2packs",
    "files",
    "files_table",
    "finished_files",
    "status",
    "avg_bps_freq",
    "avg_bps_total",
    "priority",
    "saved_articles",
    "nzo_id",
    "futuretype",
    "removed_from_queue",
    "action_line",
    "unpack_info",
    "fail_msg",
    "nzo_info",
    "custom_name",
    "password",
    "correct_password",
    "next_save",
    "save_timeout",
    "encrypted",
    "bad_articles",
    "duplicate",
    "duplicate_key",
    "oversized",
    "precheck",
    "incomplete",
    "reuse",
    "meta",
    "first_articles",
    "first_articles_count",
    "md5sum",
    "download_path",
    "servercount",
    "unwanted_ext",
    "renames",
    "time_added",
)

NzoAttributeSaver = ("cat", "pp", "script", "priority", "final_name", "password", "url")


class NzbObject(TryList):
    def __init__(
        self,
        filename: str,
        pp: Optional[int] = None,
        script: Optional[str] = None,
        nzb_fp: Optional[BinaryIO] = None,
        futuretype: bool = False,
        cat: Optional[str] = None,
        url: Optional[str] = None,
        priority: Optional[int | str] = DEFAULT_PRIORITY,
        password: Optional[str] = None,
        nzbname: Optional[str] = None,
        status: str = Status.QUEUED,
        nzo_info: Optional[NzoInfo] = None,
        reuse: Optional[str] = None,
        nzo_id: Optional[str] = None,
        dup_check: bool = True,
    ):
        super().__init__()
        self.lock: threading.RLock = threading.RLock()
        # Use original filename as basis
        self.work_name = self.filename = filename

        # User defined job name
        if nzbname:
            self.final_name = self.work_name = nzbname

        # Extract password if not explicitly set, also on URL-fetches which might have a custom name with password
        self.password = password
        if not self.password:
            # Extract before create_work_name, as it would escape the "/" on Windows
            self.work_name, self.password = scan_password(self.work_name)

            # Check for password also in filename
            if not self.password:
                _, self.password = scan_password(get_basename(filename))

        # Remove trailing .nzb/.par(2) and sanitize, future NZB's keep their URL as name
        self.final_name = self.work_name.strip()
        self.work_name = create_work_name(self.work_name)
        if not futuretype:
            self.final_name = self.work_name

        # Temporary store for custom job name for after URL-fetching
        self.custom_name = nzbname

        # Create a record of the input for pp, script, and priority
        input_pp = pp
        input_script = script
        input_priority = priority if priority != DEFAULT_PRIORITY else None

        # Determine category and find pp/script values based on input
        # Later will be re-evaluated based on import steps
        if pp is None:
            r = u = d = None
        else:
            r, u, d = pp_to_opts(pp)

        self.priority: int = NORMAL_PRIORITY
        self.set_priority(priority)  # Parse priority of input
        self.repair: bool = r  # True if we want to repair this set
        self.unpack: bool = u  # True if we want to unpack this set
        self.delete: bool = d  # True if we want to delete this set
        self.cat = cat  # User-set category
        self.script: Optional[str] = None  # External script for this set
        if is_valid_script(script):
            self.script = script

        # Information fields
        self.url = url
        self.groups = []
        self.avg_date = datetime.datetime(1970, 1, 1, 1, 0)
        self.avg_stamp = 0.0  # Avg age in seconds (calculated from avg_age)
        self.propagation_delay: Optional[float] = None  # Set during parsing
        self.correct_password: Optional[str] = None
        self.time_added: int = int(time.time())  # When the NZB was added to the queue

        # Bookkeeping values
        self.meta = {}
        self.servercount: dict[str, int] = {}  # Dict to keep bytes per server
        self.direct_unpacker: Optional[sabnzbd.directunpacker.DirectUnpacker] = None  # The DirectUnpacker instance
        # Live par2 repair sessions per set name, not saved
        self.par2_sessions: dict[str, sabnzbd.par2repair.RepairSession] = {}
        self.rar_cancellation: Optional[rars.CancellationToken] = None
        # Files a par2 repair rewrote, not saved
        self.par2_rewritten: set[str] = set()
        # When the failed articles of a file still downloading may next add par2, not saved
        self.next_prospective_add: float = 0.0
        self.bytes: int = 0  # Original bytesize
        self.bytes_par2: int = 0  # Bytes in par2 files
        self.bytes_downloaded: int = 0  # Downloaded byte
        self.bytes_tried: int = 0  # Which bytes did we try
        self.bytes_missing: int = 0  # Bytes missing from non-par2 files
        self.bad_articles: int = 0  # How many bad (non-recoverable) articles

        self.extrapars: dict[str, list[NzbFile]] = {}  # Holds the extra parfile names for all sets
        self.par2packs: dict[str, dict[str, FilePar2Info]] = {}  # Holds the par2info for each file in each set
        self.md5of16k: dict[bytes, str] = {}  # Holds the md5s of the first-16k of all files in the NZB (hash: name)

        self.files: list[NzbFile] = []  # List of all NZFs
        self.files_table: dict[str, NzbFile] = {}  # Dictionary of NZFs indexed using NZF_ID
        self.renames: dict[str, str] = {}  # Dictionary of all renamed files
        self.filenames: set[str] = set()  # Reserved filenames

        self.finished_files: list[NzbFile] = []  # List of all finished NZFs

        # The current status of the nzo eg:
        # Queued, Downloading, Repairing, Unpacking, Failed, Complete
        self.status: str = status

        self.avg_bps_freq = 0
        self.avg_bps_total = 0

        self.first_articles: list[Article] = []
        self.first_articles_count = 0
        self.saved_articles: set[Article] = set()
        self.nzo_id: Optional[str] = None

        self.duplicate: Optional[str] = None
        self.duplicate_key: Optional[str] = None

        self.futuretype = futuretype
        self.removed_from_queue = False
        self.to_be_removed = False
        self.oversized = False
        self.precheck = False
        self.incomplete = False
        self.unwanted_ext = 0
        self.reuse = reuse
        if self.status == Status.QUEUED and not reuse:
            self.precheck = cfg.pre_check()
            if self.precheck:
                self.status = Status.CHECKING

        # Store one line responses for filejoin/par2/unrar here for history display
        self.action_line = ""
        # Store the results from various filejoin/par2/unrar stages
        self.unpack_info: dict[str, list[str]] = {}
        # Stores one line containing the last failure
        self.fail_msg = ""
        # Stores various info about the nzo to be
        self.nzo_info: NzoInfo = nzo_info or {}

        self.next_save = None
        self.save_timeout = None
        self.encrypted = 0
        self.url_wait: Optional[float] = None
        self.url_tries = 0
        self.pp_active = False
        self.md5sum: Optional[str] = None

        # Path is empty in case of a future NZB
        self.download_path = ""

        # This is a slot for a future NZB, ready now
        # It can also be a retry of a failed job with no extra NZB-file
        if nzb_fp is None and not reuse:
            # For future NZB, check if we don't already have this in the queue or history
            # based on the custom name supplied by the user or the RSS feed
            if self.custom_name and dup_check:
                self.duplicate_check()
                self.handle_duplicate_action()
            return

        # Re-use existing nzo_id, when a "future" job gets it payload
        if nzo_id:
            self.nzo_id = nzo_id
            sabnzbd.NzbQueue.remove(nzo_id, delete_all_data=False)

        # Apply conversion option to final folder
        if cfg.replace_spaces():
            logging.info("Replacing spaces with underscores in %s", self.final_name)
            self.final_name = self.final_name.replace(" ", "_")
        if cfg.replace_underscores():
            logging.info("Replacing underscores with dots in %s", self.final_name)
            self.final_name = self.final_name.replace("_", ".")
        if cfg.replace_dots():
            logging.info("Replacing dots with spaces in %s", self.final_name)
            self.final_name = self.final_name.replace(".", " ")

        # Reuse the existing directory
        if reuse and os.path.exists(reuse):
            self.download_path = long_path(reuse)
        else:
            # Determine "incomplete" folder
            self.download_path = os.path.join(cfg.download_dir.get_path(), self.work_name)
            self.download_path = get_unique_dir(self.download_path, create_dir=True)
            if not self.download_path:
                raise NzbEmpty
            self.download_path = long_path(self.download_path)
            set_permissions(self.download_path)

        # Always create the admin-directory, just to be sure
        admin_dir = os.path.join(self.download_path, JOB_ADMIN)
        if not os.path.exists(admin_dir):
            create_all_dirs(admin_dir)
        self.work_name = get_filename(self.download_path)

        # When doing a retry or repair, remove old cache-files
        if reuse:
            remove_all(admin_dir, "SABnzbd_nz?_*", keep_folder=True)
            remove_all(admin_dir, "SABnzbd_article_*", keep_folder=True)

        if nzb_fp:
            full_nzb_path = save_compressed(admin_dir, filename, nzb_fp)
            try:
                sabnzbd.nzbparser.nzbfile_parser(full_nzb_path, self)
            except Exception as err:
                self.incomplete = True
                logging.warning(T("Invalid NZB file %s, skipping (error: %s)"), filename, err)
                logging.info("Traceback: ", exc_info=True)

                # Some people want to keep the broken files
                if cfg.allow_incomplete_nzb():
                    self.pause()
                else:
                    self.purge_data()
                    raise NzbEmpty

            # Check against identical checksum or series/season/episode if not repair
            # Have to check for duplicate before saving the backup, as it will
            # trigger the duplicate-detection based on the backup
            if not reuse and dup_check and not self.duplicate and self.priority != REPAIR_PRIORITY:
                self.duplicate_check()

            # Copy to backup
            backup_nzb(full_nzb_path)

        if not self.files and not reuse:
            self.purge_data()
            if self.url:
                logging.warning(T("Empty NZB file %s") + " [%s]", filename, self.url)
            else:
                logging.warning(T("Empty NZB file %s"), filename)
            raise NzbEmpty

        if cat is None:
            for metacat in self.meta.get("category", ()):
                if metacat := cat_convert(metacat):
                    cat = metacat
                    break

        if cat is None:
            for grp in self.groups:
                if cat := cat_convert(grp):
                    break

        # Pickup backed-up attributes when re-using
        if reuse:
            cat, pp, script = self.load_attribs()

        # Determine category and find pp/script values
        self.cat, pp_tmp, self.script, priority = cat_to_opts(cat, pp, script, self.priority)
        self.set_priority(priority)
        self.repair, self.unpack, self.delete = pp_to_opts(pp_tmp)

        # Show first meta-password (if any), when there's no explicit password
        if not self.password and self.meta.get("password"):
            self.password = self.meta.get("password", [None])[0]

        # Check if we expect propagation delay
        if propagation_delay := cfg.propagation_delay():
            if (propagation_delay := self.avg_stamp + float(propagation_delay * 60)) > time.time():
                self.propagation_delay = propagation_delay

        # Run user pre-queue script if set and valid
        if not reuse and make_script_path(cfg.pre_script()):
            # Call the script
            accept, name, pq_pp, pq_cat, pq_script, pq_priority, pq_group = sabnzbd.newsunpack.pre_queue(self, pp, cat)

            if pq_cat:
                # An explicit pp/script/priority set upon adding the job takes precedence
                # over an implicit setting based on the category set by pre-queue
                if input_priority and not pq_priority:
                    pq_priority = input_priority
                if input_pp and not pq_pp:
                    pq_pp = input_pp
                if input_script and not pq_script:
                    pq_script = input_script

            # Accept or reject
            accept = int_conv(accept)
            if accept < 1:
                self.purge_data()
                raise NzbPreQueueRejected
            if accept == 2:
                raise NzbRejectToHistory(self, T("Pre-queue script marked job as failed"))

            # Process all options, only over-write if set by script
            # Beware that cannot do "if priority/pp", because those can
            # also have a valid value of 0, which shouldn't be ignored
            if name:
                self.set_final_name_and_scan_password(name)
                self.duplicate_check(repeat=True)
            try:
                pp = int(pq_pp)
            except Exception:
                pp = None
            if pq_cat:
                cat = pq_cat
            try:
                priority = int(pq_priority)
            except Exception:
                priority = DEFAULT_PRIORITY
            if pq_script and is_valid_script(pq_script):
                script = pq_script
            if pq_group:
                self.groups = [str(pq_group)]

            # Re-evaluate results from pre-queue script
            self.cat, pp, self.script, priority = cat_to_opts(cat, pp, script, priority)
            self.set_priority(priority)
            self.repair, self.unpack, self.delete = pp_to_opts(pp)

        # Pause if requested by the NZB-adding or the pre-queue script
        if self.priority == PAUSED_PRIORITY:
            self.pause()
            self.set_stateless_priority(self.cat)

        # Pause job when above size limit
        limit = cfg.size_limit.get_int()
        if not reuse and abs(limit) > 0.5 and self.bytes > limit:
            logging.info("Job too large, forcing low prio and paused (%s)", self.final_name)
            self.pause()
            self.oversized = True
            self.priority = LOW_PRIORITY

        # Take action on the duplicate status
        self.handle_duplicate_action()

        # Check if there is any unwanted extension in plain sight in the NZB itself
        if cfg.action_on_unwanted_extensions():
            for nzf in self.files:
                if has_unwanted_extension(nzf.filename):
                    logging.warning(T("Unwanted Extension in file %s (%s)"), nzf.filename, self.final_name)
                    # Pause, or Abort:
                    if cfg.action_on_unwanted_extensions() == 1:
                        logging.debug("Unwanted extension ... pausing")
                        self.unwanted_ext = 1
                        self.pause()
                    if cfg.action_on_unwanted_extensions() == 2:
                        logging.debug("Unwanted extension ... aborting")
                        raise NzbRejectToHistory(self, T("Aborted, unwanted extension detected"))

        if reuse:
            self.check_existing_files(self.download_path)

        # Sort the files in the queue
        self.sort_nzfs()

        # Copy known meta fields to nzo_info, if not already set
        for kw in NZO_INFO_FROM_META:
            if kw in self.meta and not self.nzo_info.get(kw):
                self.nzo_info[kw] = self.meta[kw][0]
        logging.debug("NZB nzo-info = %s", self.nzo_info)

        # Set nzo save-delay to minimum 120 seconds
        self.save_timeout = max(120, min(6.0 * self.bytes / GIGI, 300.0))

    def update_download_stats(self, bps, serverid, bytes_received):
        if bps:
            self.avg_bps_total += bps / 1024
            self.avg_bps_freq += 1
        if serverid in self.servercount:
            self.servercount[serverid] += bytes_received
        else:
            self.servercount[serverid] = bytes_received

    def add_nzf(self, nzf: NzbFile):
        """Bookkeeping when adding new files
        Only used during import, so not locked"""
        self.files.append(nzf)
        self.files_table[nzf.nzf_id] = nzf
        self.bytes += nzf.bytes

        # Only now add first article to the list
        if len(nzf.decodetable):
            self.first_articles.append(nzf.decodetable[0])
            self.first_articles_count += 1

        # Count how many bytes are available for repair
        # This is quite unreliable in case of obfuscation and broken par2 files
        if has_par2_in_filename(nzf.filename):
            self.bytes_par2 += nzf.bytes

        logging.info("File %s added to queue", nzf.filename)

    @synchronized()
    def remove_nzf(self, nzf: NzbFile) -> bool:
        if nzf in self.files:
            self.files.remove(nzf)
        if nzf not in self.finished_files:
            self.finished_files.append(nzf)
        nzf.import_finished = True
        nzf.deleted = True
        return not bool(self.files)

    def sort_nzfs(self):
        """Sort the files in the NZO based on name and type
        and then optimize for unwanted extensions search.
        """
        self.files.sort()

        # In the hunt for Unwanted Extensions:
        # The file with the unwanted extension often is in the first or the last rar file
        # So put the last rar immediately after the first rar file so that it gets detected early
        if cfg.unwanted_extensions():
            # ... only useful if there are unwanted extensions defined and there is no sorting on date
            logging.debug("Unwanted Extension: putting last rar after first rar")
            firstrarpos = lastrarpos = 0
            for nzfposcounter, nzf in enumerate(self.files):
                if RAR_RE.search(nzf.filename.lower()):
                    # a NZF found with '.rar' in the name
                    if firstrarpos == 0:
                        # this is the first .rar found, so remember this position
                        firstrarpos = nzfposcounter
                    lastrarpos = nzfposcounter
                    lastrarnzf = nzf  # The NZF itself

            if firstrarpos != lastrarpos:
                # at least two different .rar's found
                logging.debug("Unwanted Extension: First rar at %s, Last rar at %s", firstrarpos, lastrarpos)
                logging.debug("Unwanted Extension: Last rar is %s", lastrarnzf.filename)
                try:
                    # Remove and add it back after the position of the first rar
                    self.files.remove(lastrarnzf)
                    self.files.insert(firstrarpos + 1, lastrarnzf)
                except Exception:
                    logging.debug("The lastrar swap did not go well")

    @synchronized()
    def reset_all_try_lists(self):
        """Reset all try lists. Locked so reset is performed
        for all items at the same time without chance of another
        thread changing any of the items while we are resetting"""
        for nzf in self.files:
            nzf.reset_all_try_lists()
        self.reset_try_list()

    @synchronized()
    def postpone_pars(self, parset: str):
        """Move all vol-par files matching 'parset' to the extrapars table"""
        # Create new extrapars if it didn't already exist
        # For example if created when the first par2 file was missing
        if parset not in self.extrapars:
            self.extrapars[parset] = []

        blocksize = next((info.blocksize for info in (self.par2packs.get(parset) or {}).values() if info.blocksize), 0)

        for xnzf in self.files[:]:
            # Allow re-analysis in case the name was changed by yEnc-header
            setname, vol, block = analyse_par2(xnzf.filename, size=xnzf.bytes, blocksize=blocksize)
            # Don't postpone header-only-files, so we can extract all
            # possible md5of16k and par2packs's even if the filenames are bad
            # Usually they are all downloaded as first_articles
            # We match on exact match
            if setname and block and parset.lower() == setname.lower():
                xnzf.set_par2(parset, vol, block)
                # Don't postpone if all par2 are desired and should be kept or not repairing
                if self.repair and not (cfg.enable_all_par() and not cfg.enable_par_cleanup()):
                    self.extrapars[parset].append(xnzf)
                    self.files.remove(xnzf)
                    # Already count these bytes as done
                    self.bytes_tried += xnzf.bytes_left

        # Sort the sets
        for setname in self.extrapars:
            self.extrapars[setname].sort(key=lambda x: x.blocks)

        # Also re-parse all filenames in case par2 came after first articles
        self.verify_all_filenames_and_resort()

    @synchronized()
    def handle_par2(self, nzf: NzbFile, filepath):
        """Check if file is a par2 and build up par2 collection"""
        # Need to remove it from the other set it might be in
        self.remove_extrapar(nzf)

        # Reparse
        setname, vol, block = analyse_par2(nzf.filename, filepath)
        nzf.set_par2(setname, vol, block)

        # Parse the file contents for hashes
        set_id, pack = parse_par2_file(filepath, nzf.nzo.md5of16k)

        # If we couldn't parse it, we ignore it
        if set_id and pack:
            if pack not in self.par2packs.values():
                logging.debug("Got par2pack for set %s", nzf.setname)
                # Verify that we are not over-writing existing set with the same name, but different values
                if setname in self.par2packs:
                    logging.debug("Found duplicate par2pack-setname: %s, using set ID: %s", setname, set_id)
                    setname = set_id
                # Replaced whole and never changed in place, so readers need no lock
                self.par2packs = {**self.par2packs, setname: pack}
                for xnzf in itertools.chain(self.files, self.finished_files):
                    xnzf.apply_par2_file_size()
                # See if we need to postpone some pars
                self.postpone_pars(setname)
            else:
                # Need to add this to the set, first need setname
                for setname in self.par2packs:
                    if self.par2packs[setname] == pack:
                        break

                # Change the properties
                nzf.set_par2(setname, vol, block)
                logging.debug("Got additional par2pack for set %s", nzf.setname)

            # Make sure it exists, could be removed by newsunpack
            if setname not in self.extrapars:
                self.extrapars[setname] = []
            self.extrapars[setname].append(nzf)

        elif self.repair:
            # For some reason this par2 file is broken but we still want repair
            self.promote_par2(nzf)

        # Is it an obfuscated file?
        if get_ext(nzf.filename) != ".par2":
            # Do cheap renaming so it gets better picked up by par2
            # Only basename has to be the same
            new_fname = get_unique_filename(os.path.join(self.download_path, "%s.par2" % setname))
            renamer(filepath, new_fname)
            self.renamed_file(get_filename(new_fname), nzf.filename)
            nzf.filename = get_filename(new_fname)

    @synchronized()
    def promote_par2(self, nzf: NzbFile):
        """In case of a broken par2 or missing par2, move another
        of the same set to the top (if we can find it)
        """
        setname, _vol, _block = analyse_par2(nzf.filename)
        # Now we need to identify if we have more in this set
        if setname and self.repair:
            # Maybe it was the first one
            if setname not in self.extrapars:
                self.postpone_pars(setname)
            # Get the next one
            for new_nzf in self.extrapars[setname]:
                # Add it to the top
                if self.add_parfile(new_nzf):
                    return True
        return False

    @synchronized()
    def blocks_destroyed(self, setname: str) -> Optional[int]:
        """Par2 blocks of a set that the failed articles have destroyed.
        None when the set has no block geometry, a file was not direct-written, or a file
        holds articles reloaded on a retry, which cannot be placed.
        """
        par2pack = self.par2packs.get(setname)
        if not par2pack:
            return None

        by_name = {nzf.filename: nzf for nzf in self.finished_files}
        destroyed = 0
        for filename, par2info in par2pack.items():
            if not par2info.blocksize or not par2info.blockcount:
                return None
            if nzf := by_name.get(filename):
                if not nzf.direct_written:
                    return None
                if any(article.on_disk and article.crc32 is None for article in nzf.decodetable):
                    return None
                ranges = [
                    (article.data_begin, article.data_begin + article.data_size)
                    for article in nzf.decodetable
                    if article.crc32 is not None
                    and (article.on_disk or article.decoded)
                    and article.data_begin is not None
                    and article.data_size
                ]
                destroyed += uncovered_blocks(ranges, par2info.blocksize, par2info.blockcount, par2info.filesize)
        return destroyed

    def par2_file_size(self, filename: str) -> Optional[int]:
        """The size a par2 set records for a file, when one describes it"""
        for par2pack in self.par2packs.values():
            if par2pack and (par2info := par2pack.get(filename)):
                return par2info.filesize
        return None

    def par2_block_size(self, filename: str) -> int:
        """The block size of the par2 set that describes a file, otherwise the one every set
        of the job shares, and 0 while there is none"""
        shared = set()
        for par2pack in self.par2packs.values():
            if par2pack and (par2info := par2pack.get(filename)):
                return par2info.blocksize
            shared.update(par2info.blocksize for par2info in par2pack.values() if par2info.blocksize)
        return shared.pop() if len(shared) == 1 else 0

    @synchronized()
    def blocks_beyond_recovery(self) -> bool:
        """Whether a set has lost more blocks than all of its recovery blocks could rebuild"""
        for setname in self.par2packs:
            destroyed = self.blocks_destroyed(setname)
            # Recovery blocks the NZB holds for the set, downloaded or not
            parfiles = {
                id(nzf): nzf for nzf in self.files + self.finished_files if nzf.is_par2 and nzf.setname == setname
            }
            parfiles.update({id(nzf): nzf for nzf in self.extrapars.get(setname, [])})
            available = sum(nzf.blocks for nzf in parfiles.values())
            if destroyed is not None and destroyed > available:
                logging.info(
                    "Set %s lost %s blocks against %s recovery blocks in %s",
                    setname,
                    destroyed,
                    available,
                    self.final_name,
                )
                return True
        return False

    def get_extra_blocks(self, setname: str, needed_blocks: int) -> int:
        """We want par2-files of all sets that are similar to this one
        So that we also can handle multi-sets with duplicate filenames
        Returns number of added blocks in case they are available
        In case of duplicate files for the same set, we might add too
        little par2 on the first add-run, but that's a risk we need to take.
        """
        logging.info("Need %s more blocks, checking blocks", needed_blocks)

        avail_blocks = 0
        block_list = []
        for setname_search in self.extrapars:
            # Do it for our set, or highlight matching one
            # We might catch too many par2's, but that's okay
            if setname_search == setname or difflib.SequenceMatcher(None, setname, setname_search).ratio() > 0.85:
                for nzf in self.extrapars[setname_search]:
                    # Don't count extrapars that are completed already
                    if nzf.completed or nzf in self.finished_files:
                        continue
                    block_list.append(nzf)
                    avail_blocks += nzf.blocks

        # Sort the smallest blocks first
        block_list.sort(key=lambda x: x.blocks, reverse=False)
        logging.info("%s blocks available", avail_blocks)

        # Enough?
        if avail_blocks >= needed_blocks:
            added_blocks = 0
            for new_nzf in block_list:
                if self.add_parfile(new_nzf):
                    added_blocks += new_nzf.blocks
                    if added_blocks >= needed_blocks:
                        break
            else:
                # End of block_list reached with insufficient blocks added
                return 0

            logging.info("Added %s blocks to %s", added_blocks, self.final_name)
            return added_blocks
        else:
            # Not enough
            return 0

    @synchronized()
    def remove_article(self, article: Article, success: bool) -> tuple[bool, bool]:
        """Remove article from the NzbFile and do check if it can succeed"""
        job_can_succeed = True
        nzf = article.nzf

        # Update all statistics
        # Ignore bytes from par2 files that were postponed
        if nzf in self.files:
            self.bytes_tried += article.bytes
        if not success:
            # Only track missing bytes of non-par2 files; par2 absence does not
            # mean the job cannot succeed
            if not nzf.is_par2:
                self.bytes_missing += article.bytes

            # Sometimes a few CRC errors are still fine, abort otherwise
            if self.bad_articles > MAX_BAD_ARTICLES:
                self.abort_direct_unpacker()
        else:
            # Increase counter of actually finished bytes
            self.bytes_downloaded += article.bytes

        # First or regular article?
        if article.lowest_partnum and self.first_articles and article in self.first_articles:
            self.first_articles.remove(article)

            # All first articles done?
            if not self.first_articles:
                # Do we have rename information from par2
                if self.md5of16k:
                    self.verify_all_filenames_and_resort()

                # Check the availability of these first articles
                if cfg.fail_hopeless_jobs() and cfg.fast_fail():
                    job_can_succeed = self.check_first_article_availability()

        # Remove from file-tracking
        file_done = nzf.remove_article(article, success)
        if not success and article.lowest_partnum:
            self.match_par2_blocks(nzf)
        elif success and not nzf.filename_checked and nzf.decodetable[0].failed:
            self.match_par2_blocks(nzf, article)

        # File completed, remove and do checks
        if file_done:
            self.remove_nzf(nzf)

            # Add extra parfiles when the file lost articles and not pre-checking
            if nzf.bytes_left and not nzf.is_par2 and not self.precheck:
                if self.extrapars:
                    self.prospective_add(nzf)
                if job_can_succeed and not self.reuse and cfg.fail_hopeless_jobs():
                    job_can_succeed = not self.blocks_beyond_recovery()
        elif (
            not success
            and self.extrapars
            and not self.precheck
            and (now := time.monotonic()) >= self.next_prospective_add
        ):
            self.next_prospective_add = now + PROSPECTIVE_ADD_INTERVAL
            self.prospective_add(nzf)

        # Check if we can succeed when we have missing articles
        # Skip check if retry or first articles already deemed it hopeless
        if not success and job_can_succeed and not self.reuse and cfg.fail_hopeless_jobs():
            job_can_succeed, _ = self.check_availability_ratio()

        # Abort the job due to failure
        if not job_can_succeed:
            self.fail_msg = T("Aborted, cannot be completed") + " - https://sabnzbd.org/not-complete"
            self.set_unpack_info("Download", self.fail_msg)
            logging.debug('Abort job "%s", due to impossibility to complete it', self.final_name)
            return True, True

        # Check if there are any files left here, so the check is inside the NZO_LOCK
        return file_done, not self.files

    def check_existing_files(self, wdir: str):
        """Check if downloaded files already exits, for these set NZF to complete"""
        fix_unix_encoding(wdir)

        # Get a list of already present files, ignore folders. Par2 can name a file inside a
        # sub-directory of the job, so look there too, but never inside the admin folder.
        existing_files = [
            os.path.relpath(path, wdir)
            for path in listdir_full(wdir)
            if JOB_ADMIN not in path and "." in get_filename(path)
        ]

        # Substitute renamed files
        if renames := load_data(RENAMES_FILE, self.admin_path, remove=True):
            for name, old_name in renames.items():
                self.renamed_file(name, old_name)

        # Looking for the longest name first, minimizes the chance on a mismatch
        existing_files.sort(key=len)

        # The NZFs should be tried shortest first, to improve the chance on a proper match
        nzfs = self.files[:]
        nzfs.sort(key=lambda x: len(x.filename))

        # Mapping of filename to bitmap of articles already on disk
        on_disk_lookup: dict[str, list[bool]] = {}
        if cfg.direct_write() and (on_disk_data := load_data(ONDISK_FILE, self.admin_path, remove=True)):
            _, mapping = on_disk_data
            on_disk_lookup: dict[str, list[bool]] = mapping

        # Flag files from NZB that already exist as finished
        for existing_filename in existing_files[:]:
            for nzf in nzfs:
                if existing_filename in nzf.filename or nzf.filename == self.renames.get(existing_filename, None):
                    logging.info("Matched file %s to %s of %s", existing_filename, nzf.filename, self.final_name)
                    nzf.filename = existing_filename
                    nzf.filename_checked = True
                    nzf.filepath = os.path.join(self.download_path, existing_filename)
                    self.filenames.add(existing_filename)
                    existing_files.remove(existing_filename)

                    # Does the finished file have missing articles
                    if on_disks := on_disk_lookup.get(existing_filename, None):
                        if not nzf.import_finished:
                            nzf.finish_import()
                        for index, on_disk in enumerate(on_disks):
                            if on_disk:
                                article = nzf.decodetable[index]
                                article.on_disk = True
                                self.remove_article(article, True)
                    else:
                        # Since not import_finished will only contain first articles
                        for article in nzf.decodetable:
                            article.on_disk = True
                        # Mark as assembled so when it is imported the articles are marked on_disk
                        nzf.assembled = True
                        self.remove_nzf(nzf)
                        nzfs.remove(nzf)

                        # Set bytes correctly
                        nzf.bytes_left = 0
                        self.bytes_tried += nzf.bytes
                        self.bytes_downloaded += nzf.bytes
                    break

        # Create an NZF for each remaining existing file
        try:
            for existing_filename in existing_files:
                # Create NZF's using basic information
                filepath = os.path.join(wdir, existing_filename)
                logging.info("Existing file %s added to %s", existing_filename, self.final_name)
                tup = os.stat(filepath)
                tm = datetime.datetime.fromtimestamp(tup.st_mtime)
                nzf = NzbFile(tm, existing_filename, [], tup.st_size, self)
                self.files.append(nzf)
                self.files_table[nzf.nzf_id] = nzf
                nzf.filename = existing_filename
                if not nzf.articles:
                    self.remove_nzf(nzf)

                # Set bytes correctly
                nzf.bytes_left = 0
                self.bytes += nzf.bytes
                self.bytes_tried += nzf.bytes
                self.bytes_downloaded += nzf.bytes
        except Exception:
            logging.error(T("Error importing %s"), self.final_name)
            logging.info("Traceback: ", exc_info=True)

        # Process all the par2 files in one go, because handle_par2
        # otherwise updates the byte-counters incorrectly.
        for nzf in self.finished_files:
            filepath = os.path.join(wdir, nzf.filename)
            if is_par2_file(filepath):
                self.handle_par2(nzf, filepath)
                self.bytes_par2 += nzf.bytes

    @property
    def pp(self) -> Optional[int]:
        if self.repair is None:
            return None
        else:
            return opts_to_pp(self.repair, self.unpack, self.delete)

    @property
    def propagation_delay_left(self) -> int:
        """Returns number of propagation minutes remaining, if any.
        It could return seconds, but the numerical value is only used in the queue."""
        if self.propagation_delay:
            if (time_left := self.propagation_delay - time.time()) > 0:
                return int(time_left / 60 + 0.5)
            # We can remove the value, to skip any further calculations
            self.propagation_delay = None
        return 0

    def set_pp(self, value: int):
        self.repair, self.unpack, self.delete = pp_to_opts(value)
        logging.info("Set pp=%s for job %s", value, self.final_name)
        # Abort unpacking if not desired anymore
        if not self.unpack:
            self.abort_direct_unpacker()

    def set_priority(self, value: Optional[int | str]):
        """Check if this is a valid priority"""
        # When unknown (0 is a known one), set to DEFAULT
        if value == "" or value is None:
            self.priority = DEFAULT_PRIORITY
            return

        # Convert input
        value = int_conv(value)
        if value in (
            REPAIR_PRIORITY,
            FORCE_PRIORITY,
            HIGH_PRIORITY,
            NORMAL_PRIORITY,
            LOW_PRIORITY,
            DEFAULT_PRIORITY,
            PAUSED_PRIORITY,
            STOP_PRIORITY,
        ):
            self.priority = value
            return

        # Invalid value, set to normal priority
        self.priority = NORMAL_PRIORITY

    def set_stateless_priority(self, category: str):
        """Find a priority that doesn't set a job state, starting from the given category,
        for jobs to fall back to after their priority was set to PAUSED or DUP. The fallback
        priority cannot be another state-setting priority or FORCE; the latter could override
        the job state immediately after it was set."""
        cat_options = [category]
        if category != "*":
            cat_options.append("default")

        for cat in cat_options:
            prio = cat_to_opts(cat)[3]
            if prio not in (PAUSED_PRIORITY, FORCE_PRIORITY):
                self.priority = prio
                break
        else:
            self.priority = NORMAL_PRIORITY

    @property
    def labels(self):
        """Return (translated) labels of job"""
        labels = []
        if self.duplicate in (DuplicateStatus.DUPLICATE, DuplicateStatus.SMART_DUPLICATE):
            labels.append(T("DUPLICATE"))
        if self.duplicate in (
            DuplicateStatus.DUPLICATE_ALTERNATIVE,
            DuplicateStatus.SMART_DUPLICATE_ALTERNATIVE,
        ):
            labels.append(T("ALTERNATIVE"))
        if self.encrypted > 0:
            labels.append(T("ENCRYPTED"))
        if self.oversized:
            labels.append(T("TOO LARGE"))
        if self.incomplete:
            labels.append(T("INCOMPLETE"))
        if self.unwanted_ext:
            labels.append(T("UNWANTED"))

        # Waiting for URL fetching
        if isinstance(self.url_wait, float):
            dif = int(self.url_wait - time.time() + 0.5)
            if dif > 0:
                labels.append(T("WAIT %s sec") % dif)

        # Propagation delay label
        if self.propagation_delay_left and self.priority != FORCE_PRIORITY:
            labels.append(T("PROPAGATING %s min") % self.propagation_delay_left)  # Queue indicator: propagation of post

        return labels

    @property
    def final_name_with_password(self):
        if self.password:
            return "%s / %s" % (self.final_name, self.password)
        else:
            return self.final_name

    def set_final_name_and_scan_password(self, name, password=None):
        if isinstance(name, str):
            if password is not None:
                self.password = password
            else:
                name, password = scan_password(name)
                if password is not None:
                    self.password = password

            self.final_name = sanitize_foldername(name)
            self.save_to_disk()

    @property
    def direct_unpack_progress(self) -> Optional[str]:
        """Report status of current Direct Unpack, if one is active"""
        if self.direct_unpacker and self.direct_unpacker.cancellation:
            return self.direct_unpacker.get_formatted_stats()

    @property
    def pp_or_finished(self):
        """We don't want any more articles if we are post-processing or in the final state"""
        return self.pp_active or self.status in (Status.COMPLETED, Status.DELETED, Status.FAILED)

    def pause(self):
        self.status = Status.PAUSED
        # Prevent loss of paused state when terminated
        if self.nzo_id and not self.removed_from_queue:
            self.save_to_disk()

    def resume(self):
        self.status = Status.QUEUED
        if self.encrypted > 0:
            # If user resumes after encryption warning, no more auto-pauses
            self.encrypted = 2
        # If user resumes after warning, reset duplicate/oversized/incomplete/unwanted indicators
        self.oversized = False
        self.incomplete = False
        if self.unwanted_ext:
            # If user resumes after "unwanted" warning, no more auto-pauses
            self.unwanted_ext = 2
        if self.duplicate:
            self.duplicate = DuplicateStatus.DUPLICATE_IGNORED

    @synchronized()
    def reset_lost_articles(self):
        """Download again the decoded articles of a restored job that were neither written nor saved"""
        refetch = []
        for nzf in itertools.chain(self.files, self.finished_files):
            # A finished file with articles left was removed by the user
            if nzf.assembled or (nzf.deleted and nzf.articles):
                continue
            with nzf.lock:
                for article in nzf.decodetable:
                    if not article.decoded or article.on_disk or article.failed:
                        continue
                    if article.art_id and os.path.exists(os.path.join(self.admin_path, article.art_id)):
                        continue
                    logging.info("Data of %s was lost, downloading it again", article)
                    article.decoded = False
                    article.crc32 = None
                    self.saved_articles.discard(article)
                    if article not in nzf.articles:
                        nzf.articles[article] = article
                        nzf.bytes_left += article.bytes
                        self.bytes_downloaded -= article.bytes
                        self.bytes_tried -= article.bytes
                if nzf.deleted and nzf.articles:
                    refetch.append(nzf)
        for nzf in refetch:
            self.finished_files.remove(nzf)
            self.files.insert(0, nzf)
            nzf.deleted = False

    @synchronized()
    def add_parfile(self, parfile: NzbFile) -> bool:
        """Add parfile to the files to be downloaded
        Add it to the start so we try it first
        Resets try list just to be sure
        Adjust download-size accordingly
        Returns False when the file couldn't be added
        """
        if not parfile.completed and parfile not in self.files and parfile not in self.finished_files:
            parfile.reset_try_list()
            # Reset NZO TryList
            self.reset_try_list()
            self.files.insert(0, parfile)
            self.bytes_tried -= parfile.bytes_left
            return True
        return False

    @synchronized()
    def remove_extrapar(self, parfile: NzbFile):
        """Remove par file from any/all sets"""
        for parset in list(self.extrapars):
            if parfile in self.extrapars[parset]:
                self.extrapars[parset].remove(parfile)
            # Remove empty sets, when we found (based on md5of16k pack)
            # that all par2 files actually belong to a different set
            if not self.extrapars[parset]:
                self.extrapars.pop(parset)

    @synchronized()
    def prospective_add(self, nzf: NzbFile):
        """Add par2 files to compensate for missing articles"""
        # Get some blocks!
        if not nzf.is_par2:
            # Whether a finished file lost articles that no par2 set accounts for
            described = set()
            for par2pack in self.par2packs.values():
                described.update(par2pack)
            unmapped = any(
                finished.bytes_left and not finished.is_par2 and finished.filename not in described
                for finished in self.finished_files
            ) or any(
                not downloading.is_par2
                and downloading.filename not in described
                and any(article.failed for article in downloading.decodetable)
                for downloading in self.files
            )
            for parset in self.extrapars:
                # Due to strong obfuscation on article-level the parset could have a different name
                # than the files. Because of that we just add the required number of par2-blocks
                # from all the sets. This probably means we get too much par2, but it's worth it.
                needed = self.blocks_destroyed(parset)
                if needed is None:
                    # No block geometry for this set, so fall back to counting articles
                    needed = self.bad_articles
                else:
                    par2pack = self.par2packs[parset]
                    for downloading in self.files:
                        if par2info := par2pack.get(downloading.filename):
                            needed += downloading.lost_blocks(
                                par2info.blocksize, par2info.blockcount, par2info.filesize
                            )
                    if unmapped:
                        # Some of the damage counts against no set
                        needed = max(needed, self.bad_articles)
                # Blocks already asked for
                blocks_have = sum(
                    parfile.blocks
                    for parfile in self.extrapars[parset]
                    if parfile.completed or parfile in self.files or parfile in self.finished_files
                )
                blocks_new = 0
                for new_nzf in self.extrapars[parset]:
                    # Enough now?
                    if blocks_have >= needed:
                        break
                    if self.add_parfile(new_nzf):
                        blocks_have += new_nzf.blocks
                        blocks_new += new_nzf.blocks
                if blocks_new:
                    logging.info("Prospectively added %s repair blocks to %s", blocks_new, self.final_name)
            # Reset NZO TryList
            self.reset_try_list()

    def add_to_direct_unpacker(self, nzf: NzbFile):
        """Start or add to DirectUnpacker"""
        if not self.direct_unpacker:
            sabnzbd.directunpacker.DirectUnpacker(self)
        self.direct_unpacker.add(nzf)

    def abort_direct_unpacker(self):
        """Abort any running DirectUnpackers"""
        # During nzo creation the property doesn't exist yet
        if hasattr(self, "direct_unpacker") and self.direct_unpacker:
            self.direct_unpacker.abort()

    def check_availability_ratio(self) -> tuple[bool, float]:
        """Determine if we are still meeting the required ratio"""
        availability_ratio = req_ratio = cfg.req_completion_rate()

        # Rare case where the NZB only consists of par2 files
        if self.bytes > self.bytes_par2:
            # Calculate ratio based on byte-statistics, only counting missing non-par2 bytes
            # since par2 is repair data and its absence does not mean the job cannot succeed
            # nzo.bytes contains both regular files and par2 files
            availability_ratio = 100 * (self.bytes - self.bytes_missing) / (self.bytes - self.bytes_par2)

        logging.debug(
            "Availability ratio=%.2f, bad articles=%d, total bytes=%d, missing bytes=%d, par2 bytes=%d",
            availability_ratio,
            self.bad_articles,
            self.bytes,
            self.bytes_missing,
            self.bytes_par2,
        )

        # When there is no or little par2, we allow a few bad articles
        # This way RAR-only jobs might still succeed
        if self.bad_articles <= MAX_BAD_ARTICLES:
            return True, req_ratio

        # Check based on availability ratio
        return availability_ratio >= req_ratio, availability_ratio

    def check_first_article_availability(self) -> bool:
        """Use the first articles to see if
        it's likely the job will succeed
        """
        # Ignore this check on retry
        if not self.reuse:
            # Ignore undamaged or small downloads
            if self.bad_articles and self.first_articles_count >= 10:
                # We need a float-division, see if more than 80% is there
                if self.bad_articles / self.first_articles_count >= 0.8:
                    return False
        return True

    @synchronized()
    def set_download_report(self):
        """Format the stats for the history information"""
        # Pretty-format the per-server stats
        if self.servercount:
            # Sort the servers first
            servers = config.get_servers()
            server_names = sorted(
                servers,
                key=lambda svr: "%02d%s" % (servers[svr].priority(), servers[svr].displayname().lower()),
            )
            msgs = [
                "%s=%sB" % (servers[server_name].displayname(), to_units(self.servercount[server_name]))
                for server_name in server_names
                if server_name in self.servercount
            ]
            self.set_unpack_info("Servers", ", ".join(msgs), unique=True)

            # In case there were no bytes available at all of this download
            # we list the number of bytes we used while trying
            if not self.bytes_downloaded:
                self.bytes_downloaded = sum(self.servercount.values())

        # Format information about the download itself
        download_msgs = []
        if self.avg_bps_total and self.bytes_downloaded and self.avg_bps_freq:
            # Get the seconds it took to complete the download
            avg_bps = self.avg_bps_total / self.avg_bps_freq
            download_time = int_conv(self.bytes_downloaded / (avg_bps * 1024))
            self.nzo_info["download_time"] = download_time

            # Format the total time the download took, in days, hours, and minutes, or seconds.
            complete_time = format_time_string(download_time)
            download_msgs.append(
                T("Downloaded in %s at an average of %sB/s") % (complete_time, to_units(avg_bps * 1024))
            )
            download_msgs.append(T("Age") + ": " + calc_age(self.avg_date, True))

        bad = self.nzo_info.get("bad_articles", 0)
        miss = self.nzo_info.get("missing_articles", 0)
        dups = self.nzo_info.get("duplicate_articles", 0)

        if bad:
            download_msgs.append(T("%s articles were malformed") % bad)
        if miss:
            download_msgs.append(T("%s articles were missing") % miss)
        if dups:
            download_msgs.append(T("%s articles had non-matching duplicates") % dups)
        self.set_unpack_info("Download", "<br/>".join(download_msgs), unique=True)

        # Add RSS source
        if rss_feed := self.nzo_info.get("RSS"):
            self.set_unpack_info("RSS", rss_feed, unique=True)
        self.set_unpack_info("Source", self.url or self.filename, unique=True)

    @synchronized()
    def increase_bad_articles_counter(self, bad_article_type: BadArticleType):
        """Record information about bad articles. Should be called before
        register_article, which triggers the availability check."""
        if bad_article_type not in self.nzo_info:
            self.nzo_info[bad_article_type] = 0
        self.nzo_info[bad_article_type] += 1
        self.bad_articles += 1

    def get_articles(self, server: Server, servers: list[Server], fetch_limit: int):
        """Assign articles server up to the fetch_limit"""
        articles: deque[Article] = server.article_queue
        nzf_remove_list = []

        # Did we go through all first-articles?
        if self.first_articles:
            for article_test in self.first_articles:
                article = article_test.get_article(server, servers)
                if not article:
                    break
                articles.append(article)
                if len(articles) >= fetch_limit:
                    break

        # Move on to next ones
        if not articles:
            for nzf in self.files:
                if nzf.deleted:
                    logging.debug("Skipping existing file %s", nzf.filename)
                else:
                    # Don't try to get an article if server is in try_list of nzf
                    if not nzf.server_in_try_list(server):
                        if not nzf.import_finished:
                            # Only load NZF when it's a primary server
                            # or when it's a backup server without active primaries
                            if sabnzbd.Downloader.highest_server(server):
                                nzf.finish_import()
                                # Still not finished? Something went wrong...
                                if not nzf.import_finished and not self.removed_from_queue:
                                    logging.error(T("Error importing %s"), nzf)
                                    nzf_remove_list.append(nzf)
                                    nzf.nzo.status = Status.PAUSED
                                    continue
                            else:
                                break

                        nzf.get_articles(server, servers, fetch_limit)
                        if articles:
                            break

        # Remove all files for which admin could not be read
        for nzf in nzf_remove_list:
            nzf.deleted = True
            self.files.remove(nzf)

        # If cleanup emptied the active files list, end this job
        if nzf_remove_list and not self.files:
            sabnzbd.NzbQueue.end_job(self)

        if not articles:
            # No articles for this server, block for next time
            self.add_to_try_list(server)

    @synchronized()
    def move_top_bulk(self, nzf_ids: list[str]):
        self.cleanup_nzf_ids(nzf_ids)
        if nzf_ids:
            target = list(range(len(nzf_ids)))

            while 1:
                self.move_up_bulk(nzf_ids, cleanup=False)

                pos_nzf_table = self.build_pos_nzf_table(nzf_ids)

                keys = list(pos_nzf_table)
                keys.sort()

                if target == keys:
                    break

    @synchronized()
    def move_bottom_bulk(self, nzf_ids):
        self.cleanup_nzf_ids(nzf_ids)
        if nzf_ids:
            target = list(range(len(self.files) - len(nzf_ids), len(self.files)))

            while 1:
                self.move_down_bulk(nzf_ids, cleanup=False)

                pos_nzf_table = self.build_pos_nzf_table(nzf_ids)

                keys = list(pos_nzf_table)
                keys.sort()

                if target == keys:
                    break

    @synchronized()
    def move_up_bulk(self, nzf_ids, cleanup=True):
        if cleanup:
            self.cleanup_nzf_ids(nzf_ids)
        if nzf_ids:
            pos_nzf_table = self.build_pos_nzf_table(nzf_ids)

            while pos_nzf_table:
                pos = min(pos_nzf_table)
                nzf = pos_nzf_table.pop(pos)

                if pos > 0:
                    tmp_nzf = self.files[pos - 1]
                    if tmp_nzf.nzf_id not in nzf_ids:
                        self.files[pos - 1] = nzf
                        self.files[pos] = tmp_nzf

    @synchronized()
    def move_down_bulk(self, nzf_ids, cleanup=True):
        if cleanup:
            self.cleanup_nzf_ids(nzf_ids)
        if nzf_ids:
            pos_nzf_table = self.build_pos_nzf_table(nzf_ids)

            while pos_nzf_table:
                pos = max(pos_nzf_table)
                nzf = pos_nzf_table.pop(pos)

                if pos < len(self.files) - 1:
                    tmp_nzf = self.files[pos + 1]
                    if tmp_nzf.nzf_id not in nzf_ids:
                        self.files[pos + 1] = nzf
                        self.files[pos] = tmp_nzf

    @synchronized()
    def verify_nzf_filename(self, nzf: NzbFile, yenc_filename: Optional[str] = None):
        """Get filename from par2-info or from yenc"""
        # Already done?
        if nzf.filename_checked:
            return

        # If we have the md5, use it to rename
        if nzf.md5of16k and self.md5of16k:
            # Don't check again, even if no match
            nzf.filename_checked = True
            # Find the match and rename
            if new_filename := self.md5of16k.get(nzf.md5of16k, None):
                # Was it even new?
                if new_filename != nzf.filename:
                    logging.info("Detected filename based on par2: %s -> %s", nzf.filename, new_filename)
                    if not self.rename_nzf(nzf, new_filename):
                        nzf.filename_checked = False
                return

        # Fallback to yenc/nzb name (also when there is no partnum=1)
        # We also keep the NZB name in case it ends with ".par2" (usually correct)
        if (
            yenc_filename
            and yenc_filename != nzf.filename
            and not is_probably_obfuscated(yenc_filename)
            and not sabnzbd.par2file.has_par2_in_filename(nzf.filename)
        ):
            logging.info("Detected filename from yenc or uu: %s -> %s", nzf.filename, yenc_filename)
            self.rename_nzf(nzf, yenc_filename)

    @synchronized()
    def match_par2_blocks(self, nzf: NzbFile, article: Optional[Article] = None):
        """Name a file whose first article failed from the par2 blocks its intact articles cover.
        With an article, all of them are only checked when a block it touches matches one candidate."""
        if (
            nzf.filename_checked
            or nzf.md5of16k
            or nzf.is_par2
            or nzf.type == "uu"
            or not (nzf.decodetable and nzf.decodetable[0].failed)
        ):
            return
        checked = {xnzf.filename for xnzf in itertools.chain(self.files, self.finished_files) if xnzf.filename_checked}
        candidates = [
            par2info
            for par2pack in self.par2packs.values()
            for par2info in par2pack.values()
            if par2info.blockcrcs and par2info.filename not in checked
        ]
        if not candidates:
            return

        articles = nzf.decodetable
        if article is not None:
            if not article.data_size or article.data_begin is None:
                return
            span = max(candidate.blocksize for candidate in candidates) // article.data_size + 2
            # All but the last article usually have the same size
            index = article.data_begin // article.data_size
            if index >= len(nzf.decodetable) or nzf.decodetable[index] is not article:
                index = nzf.decodetable.index(article)
            articles = nzf.decodetable[max(index - span, 0) : index + span + 1]

        intact = [
            xarticle
            for xarticle in articles
            if xarticle.crc32 is not None
            and not xarticle.failed
            and xarticle.data_begin is not None
            and xarticle.data_size
        ]
        last_end = None
        if nzf.import_finished and intact and intact[-1] is nzf.decodetable[-1]:
            last_end = intact[-1].data_begin + intact[-1].data_size

        if article is not None:
            if par2_block_matches(
                intact, last_end, candidates, article.data_begin, article.data_begin + article.data_size
            )[0]:
                self.match_par2_blocks(nzf)
        elif par2info := match_par2_blocks(intact, last_end, candidates):
            logging.info("Detected filename based on par2 blocks: %s -> %s", nzf.filename, par2info.filename)
            nzf.filename_checked = True
            if par2info.filename != nzf.filename and not self.rename_nzf(nzf, par2info.filename):
                nzf.filename_checked = False

    @synchronized()
    def rename_nzf(self, nzf: NzbFile, filename: str) -> bool:
        """Give a file a new name, renaming it on disk if it was already created.
        False when the file keeps its old name."""
        old_filename = nzf.filename
        if nzf.filepath:
            filename = sanitize_filename(filename, allow_subdirs=True)
            if filename == old_filename:
                return True
            # A name that is not checked only takes a free name
            if not nzf.filename_checked and (
                filename in self.filenames or os.path.lexists(os.path.join(self.download_path, filename))
            ):
                return False
            if not self.move_nzf_file(nzf, filename):
                return False
        else:
            self.renamed_file(filename, old_filename)
            nzf.filename = filename
        nzf.apply_par2_file_size(old_filename)
        return True

    @synchronized()
    def move_nzf_file(self, nzf: NzbFile, filename: str) -> bool:
        """Rename a file already on disk to a unique name based on filename.
        The old name is kept if that fails."""
        try:
            self.free_filename(nzf, filename)
            new_filename, path = self.get_unique_filepath(filename)
        except ValueError:
            logging.info("Cannot rename %s to %s", nzf.filename, filename, exc_info=True)
            return False
        try:
            nzf.rename(path)
        except OSError:
            logging.info("Could not rename %s to %s", nzf.filepath, path, exc_info=True)
            self.filenames.discard(new_filename)
            return False
        self.filenames.discard(nzf.filename)
        self.renamed_file(new_filename, nzf.filename)
        nzf.filename = new_filename
        return True

    @synchronized()
    def free_filename(self, nzf: NzbFile, filename: str):
        """A file without a checked name never blocks the checked name of another, it is moved aside"""
        if nzf.filename_checked:
            for holder in self.files:
                if (
                    holder is not nzf
                    and holder.filepath
                    and not holder.filename_checked
                    and holder.filename == filename
                ):
                    logging.info("Moving %s aside for %s", filename, nzf.filename)
                    if self.move_nzf_file(holder, filename):
                        holder.apply_par2_file_size(filename)

    @synchronized()
    def verify_all_filenames_and_resort(self):
        """Verify all filenames based on par2 info and then re-sort files.
        Locked so all files are verified at once without interruptions.
        """
        logging.info("Checking all filenames for %s", self.final_name)
        for nzf_verify in self.files:
            self.verify_nzf_filename(nzf_verify)
            self.match_par2_blocks(nzf_verify)
        logging.info("Re-sorting %s after getting filename information", self.final_name)
        self.sort_nzfs()

        # Also trigger it again for Direct Unpack, if it's active
        if self.direct_unpacker:
            self.direct_unpacker.set_volumes_for_nzo()

    @synchronized()
    def renamed_file(self, renames_or_name: dict[str, str] | str, old_name: Optional[str] = None):
        """Save renames at various stages (Download/PP)
        to be used on Retry. Accepts strings and dicts.
        """
        if isinstance(renames_or_name, dict):
            # Add to dict
            for name, old_name in renames_or_name.items():
                if old_name is not None:
                    self.renames[os.path.normpath(name)] = self.renames.pop(old_name, old_name)
        elif old_name is not None:
            self.renames[os.path.normpath(renames_or_name)] = self.renames.pop(old_name, old_name)

    def sub_directories(self) -> set[str]:
        """Sub-folders of the download folder that this job put files in.
        Par2 sets can store their files in a folder of their own, we assemble straight into
        it, and par2cmdline can restore a file into one during repair. These are the only
        sub-folders we know about, so the rest of the download folder is left alone, see #1304.
        """
        sub_dirs = set()
        # nzf.filename is sanitized and cannot escape, names reported by par2cmdline are not
        for name in [nzf.filename for nzf in self.finished_files] + list(self.renames):
            if subdir := os.path.dirname(name):
                path = os.path.join(self.download_path, subdir)
                if same_directory(self.download_path, path) == 2:
                    sub_dirs.add(path)
        return sub_dirs

    @synchronized()
    def get_unique_filepath(self, filename: str) -> tuple[str, str]:
        """
        Ensure a unique filepath by appending .N before extension if needed.
        The filename can name a sub-directory of the job, that folder is created here.
        Returns the (unique) filename relative to the download folder and its full path.
        """
        directory = self.download_path
        base_name, ext = os.path.splitext(filename)
        candidate = filename
        path = os.path.join(directory, candidate)
        num = 1
        while candidate in self.filenames or os.path.lexists(path):
            candidate = f"{base_name}.{num}{ext}"
            path = os.path.join(directory, candidate)
            num += 1

        if subdir := os.path.dirname(candidate):
            # sanitize_filename() keeps the name local, so this should never trigger
            if points_outside(directory, path):
                raise ValueError("Refusing to write %s outside of %s" % (candidate, directory))
            if points_into_admin_dir(path, directory):
                raise ValueError("Refusing to write %s into the admin folder" % candidate)
            create_all_dirs(os.path.join(directory, subdir))

        self.filenames.add(candidate)
        return candidate, path

    @property
    def admin_path(self):
        """Return the full path for my job-admin folder"""
        return long_path(get_admin_path(self.work_name, self.futuretype))

    @property
    def admin_data_file_path(self) -> Optional[str]:
        """Return the relative path to the persisted state file"""
        if not self.nzo_id:
            return None
        if self.nzo_id.startswith("SABnzbd_nzo_"):
            # Fallback for pre-5.0 nzo_id's
            filename = self.nzo_id
        elif self.futuretype:
            filename = f"SABnzbd_nzo_{self.nzo_id}"
        else:
            filename = NZO_FILE
        return os.path.join(self.work_name, JOB_ADMIN, filename)

    @property
    def group(self):
        if self.groups:
            return self.groups[0]
        else:
            return None

    @property
    def remaining(self):
        """Return remaining bytes"""
        return self.bytes - self.bytes_tried

    @synchronized()
    def purge_data(self, delete_all_data=True):
        """Remove (all) job data"""
        logging.info(
            "[%s] Purging data for job %s (delete_all_data=%s)", caller_name(), self.final_name, delete_all_data
        )

        # Abort DirectUnpack and let it remove files
        self.abort_direct_unpacker()

        # Release the par2 repairers
        for session in self.par2_sessions.values():
            session.close()
        self.par2_sessions = {}

        # Remove all cached files
        sabnzbd.ArticleCache.purge_articles(self.saved_articles)
        sabnzbd.Assembler.clear_ready_bytes(*self.files_table.values())

        # Delete all, or just basic files
        if self.futuretype:
            # If duplicate is discarded during URL-fetches, no nzo_id is known yet
            if self.nzo_id:
                # Remove temporary file left from URL-fetches
                if self.nzo_id.startswith("SABnzbd_nzo_"):
                    remove_data(self.nzo_id, self.admin_path)
                else:
                    remove_data(f"SABnzbd_nzo_{self.nzo_id}", self.admin_path)
        elif delete_all_data:
            remove_all(self.download_path, recursive=True)
        else:
            # We remove any saved articles and save the renames file
            remove_all(self.download_path, "SABnzbd_nz?_*", keep_folder=True)
            remove_all(self.download_path, "SABnzbd_article_*", keep_folder=True)
            save_data(self.renames, RENAMES_FILE, self.admin_path, silent=True)

    def get_nzf_by_id(self, nzf_id: str) -> Optional[NzbFile]:
        if nzf_id in self.files_table:
            return self.files_table[nzf_id]

    @synchronized()
    def set_unpack_info(self, key: str, msg: str, setname: Optional[str] = None, unique: bool = False):
        """Builds a dictionary containing the stage name (key) and a message
        If unique is present, it will only have a single line message
        """
        # Make sure all messages are strings
        msg = str(msg)

        # Add name of the set
        if setname:
            msg = "[%s] %s" % (setname, msg)

        # Unique messages allow only one line per stage(key)
        if not unique:
            if key not in self.unpack_info:
                self.unpack_info[key] = []
            self.unpack_info[key].append(msg)
        else:
            self.unpack_info[key] = [msg]

    def set_action_line(self, action: Optional[str] = None, msg: Optional[str] = None):
        if action and msg:
            self.action_line = "%s: %s" % (action, msg.strip())
        else:
            self.action_line = ""
        # Make sure it's updated in the interface
        sabnzbd.misc.history_updated()

    @synchronized()
    def save_to_disk(self):
        """Save job's admin to disk"""
        self.save_attribs()
        if self.nzo_id and not self.removed_from_queue:
            save_data(self, NZO_FILE, self.admin_path)

    def save_attribs(self):
        """Save specific attributes for Retry"""
        attribs = {}
        for attrib in NzoAttributeSaver:
            attribs[attrib] = getattr(self, attrib)
        logging.debug("Saving attributes %s for %s", attribs, self.final_name)
        save_data(attribs, ATTRIB_FILE, self.admin_path, silent=True)

    def load_attribs(self) -> tuple[Optional[str], Optional[int], Optional[str]]:
        """Load saved attributes and return them to be parsed"""
        attribs = load_data(ATTRIB_FILE, self.admin_path, remove=False)
        logging.debug("Loaded attributes %s for %s", attribs, self.final_name)

        # If attributes file somehow does not exist
        if not attribs:
            return None, None, None

        # Only a subset we want to apply directly to the NZO
        for attrib in ("final_name", "priority", "url"):
            # Only set if it is present and has a value
            if attribs.get(attrib):
                setattr(self, attrib, attribs[attrib])

        # Only set password if it wasn't already set
        if not self.password and attribs.get("password"):
            self.password = attribs["password"]

        # Rest is to be used directly in the NZO-init flow
        return attribs["cat"], attribs["pp"], attribs["script"]

    @synchronized()
    def build_pos_nzf_table(self, nzf_ids: list[str]) -> dict[int, NzbFile]:
        pos_nzf_table = {}
        for nzf_id in nzf_ids:
            if nzf_id in self.files_table:
                nzf = self.files_table[nzf_id]
                pos = self.files.index(nzf)
                pos_nzf_table[pos] = nzf

        return pos_nzf_table

    @synchronized()
    def cleanup_nzf_ids(self, nzf_ids: list[str]):
        for nzf_id in nzf_ids[:]:
            if nzf_id in self.files_table:
                if self.files_table[nzf_id] not in self.files:
                    nzf_ids.remove(nzf_id)
            else:
                nzf_ids.remove(nzf_id)

    def set_duplicate_key(self):
        """Shorthand to set the key once"""
        if not self.duplicate_key:
            show_analysis = sabnzbd.sorting.BasicAnalyzer(self.final_name)

            # We can only set a duplicate key for these types
            if show_analysis.type not in ("tv", "movie", "date"):
                return

            # The key always includes the title, for movies we don't add anything else
            duplicate_key_items = [show_analysis.info.get("title", "")]
            if show_analysis.type == "tv":
                # For TV-shows we add the season and episode
                duplicate_key_items.append(str(show_analysis.info.get("season_num", "")))
                duplicate_key_items.append(str(show_analysis.info.get("episode_num", "")))
            elif show_analysis.type == "date":
                # Add date
                duplicate_key_items.append(str(show_analysis.info.get("year", "")))
                duplicate_key_items.append(str(show_analysis.info.get("month", "")))
                duplicate_key_items.append(str(show_analysis.info.get("day", "")))

            # We allow 1 proper result to bypass the detection, if desired
            if show_analysis.is_proper() and cfg.dupes_propercheck():
                duplicate_key_items.append("proper")

            self.duplicate_key = "/".join(duplicate_key_items).lower()

    def duplicate_check(self, repeat: bool = False):
        """Set the correct duplicate status"""
        if not cfg.no_dupes() and not cfg.no_smart_dupes():
            return

        # Reset status in case of a repeat analysis
        if repeat:
            self.duplicate = None
            self.duplicate_key = None

        duplicate_in_history = smart_duplicate_in_history = False
        duplicate_in_queue = smart_duplicate_in_queue = False

        with sabnzbd.db_pool.connection() as history_db:
            # Dupe check off just name or nzb contents
            if cfg.no_dupes():
                logging.debug("Duplicate checking NZB %s (md5sum=%s)", self.final_name, self.md5sum)

                duplicate_in_history = history_db.have_name_or_md5sum(self.final_name, self.md5sum)
                logging.debug("Duplicate in history: %s", duplicate_in_history)

                duplicate_in_queue = sabnzbd.NzbQueue.have_name_or_md5sum(self.final_name, self.md5sum)
                logging.debug("Duplicate in queue: %s", duplicate_in_queue)

                # The nzb can already be in the backup while the job is still in the queue, so skip on repeat
                if not repeat and not duplicate_in_history and not duplicate_in_queue and cfg.backup_for_duplicates():
                    duplicate_in_history = backup_exists(self.filename)
                    logging.debug("Duplicate in backup: %s", duplicate_in_history)

            # Dupe check off nzb filename
            if not duplicate_in_history and not duplicate_in_queue and cfg.no_smart_dupes():
                self.set_duplicate_key()
                logging.debug("Smart duplicate checking (%s): %s", self.final_name, self.duplicate_key)
                if self.duplicate_key:
                    smart_duplicate_in_history = history_db.have_duplicate_key(self.duplicate_key)
                    logging.debug("Duplicate in history: %s", smart_duplicate_in_history)

                    smart_duplicate_in_queue = sabnzbd.NzbQueue.have_duplicate_key(self.duplicate_key)
                    logging.debug("Duplicate in queue: %s", smart_duplicate_in_queue)
                else:
                    logging.debug("Unknown type, skipping smart duplicate check")

        # Set the correct status
        if smart_duplicate_in_queue:
            self.duplicate = DuplicateStatus.SMART_DUPLICATE_ALTERNATIVE
        elif duplicate_in_queue:
            self.duplicate = DuplicateStatus.DUPLICATE_ALTERNATIVE
        elif smart_duplicate_in_history:
            self.duplicate = DuplicateStatus.SMART_DUPLICATE
        elif duplicate_in_history:
            self.duplicate = DuplicateStatus.DUPLICATE

    def handle_duplicate_action(self):
        """Handle duplicate detection action"""
        # If the job is set Force in any way, ignore results of duplicate check
        if self.priority == FORCE_PRIORITY:
            self.duplicate = None

        # Take a direct action
        #  1 = Discard
        #  2 = Pause
        #  3 = Fail (move to History)
        #  4 = Tag
        if self.duplicate in (DuplicateStatus.DUPLICATE, DuplicateStatus.SMART_DUPLICATE):
            smart_duplicate = self.duplicate == DuplicateStatus.SMART_DUPLICATE
            if (not smart_duplicate and cfg.no_dupes() == 1) or (smart_duplicate and cfg.no_smart_dupes() == 1):
                # Discard
                duplicate_warning(T('Ignoring duplicate NZB "%s"'), self.final_name)
                self.purge_data()
                raise NzbRejected
            elif (not smart_duplicate and cfg.no_dupes() == 3) or (smart_duplicate and cfg.no_smart_dupes() == 3):
                # Fail (move to History)
                duplicate_warning(T('Failing duplicate NZB "%s"'), self.final_name)
                raise NzbRejectToHistory(self, T("Duplicate NZB"))
            elif (not smart_duplicate and cfg.no_dupes() == 2) or (smart_duplicate and cfg.no_smart_dupes() == 2):
                # Pause
                duplicate_warning(T('Pausing duplicate NZB "%s"'), self.final_name)
                self.pause()
            else:
                # Tag job
                duplicate_warning('%s: "%s"', T("Duplicate NZB"), self.final_name)

        # In case of alternative, just pause (unless only tagging is desired)
        if (self.duplicate == DuplicateStatus.DUPLICATE_ALTERNATIVE and cfg.no_dupes() != 4) or (
            self.duplicate == DuplicateStatus.SMART_DUPLICATE_ALTERNATIVE and cfg.no_smart_dupes() != 4
        ):
            logging.info("Pausing duplicate alternative %s", self.final_name)
            self.pause()

    @synchronized()
    def on_disk(self) -> dict[str, list[bool]]:
        """Mapping of filename to list of on_disk articles per file"""
        return {nzf.filename: bm for nzf in self.finished_files if (bm := nzf.on_disk()) is not None}

    def __getstate__(self):
        """Save to pickle file, selecting attributes"""
        dict_ = {}
        for item in NzbObjectSaver:
            dict_[item] = getattr(self, item)
        dict_["try_list"] = super().__getstate__()
        return dict_

    def __setstate__(self, dict_):
        """Load from pickle file, selecting attributes"""
        for item in NzbObjectSaver:
            try:
                setattr(self, item, dict_[item])
            except KeyError:
                # Handle new attributes
                setattr(self, item, None)
        self.lock = threading.RLock()
        super().__setstate__(dict_.get("try_list", []))

        # Set non-transferable values
        self.pp_active = False
        self.avg_stamp = time.mktime(self.avg_date.timetuple())
        self.url_wait = None
        self.url_tries = 0
        self.to_be_removed = False
        self.direct_unpacker = None
        self.par2_sessions = {}
        self.rar_cancellation = None
        self.par2_rewritten = set()
        self.next_prospective_add = 0.0
        self.filenames = set()
        for nzf in self.files_table.values():
            if nzf.filepath:
                # Relative to the download folder, it can name a sub-directory
                self.filenames.add(nzf.filename)

        # Attributes added since 3.0.0
        if self.bytes_par2 is None:
            self.bytes_par2 = 0
            for nzf in self.files + self.finished_files:
                if sabnzbd.par2file.has_par2_in_filename(nzf.filename):
                    self.bytes_par2 += nzf.bytes
        if self.download_path is None:
            self.download_path = long_path(os.path.join(cfg.download_dir.get_path(), self.work_name))
        if self.par2packs is None:
            self.par2packs = {}
        for nzf in self.files:
            nzf.apply_par2_file_size()
        if not isinstance(self.saved_articles, set):
            # Converted from list to set
            self.saved_articles = set(self.saved_articles)
        if self.time_added is None:
            # For backward compatibility with older saved NZOs
            self.time_added = 0

    def __repr__(self):
        return "<NzbObject: filename=%s, bytes=%s, nzo_id=%s>" % (self.filename, self.bytes, self.nzo_id)
