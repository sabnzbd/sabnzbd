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
sabnzbd.postproc - threaded post-processing of jobs
"""

import os
import logging
import functools
import subprocess
import time
import re
import gc
import queue
import rars
from typing import Optional

import sabnzbd
import sabnzbd.par2repair
from sabnzbd.newsunpack import (
    unpacker,
    par2_repair,
    external_processing,
    sfv_check,
    build_filelists,
    rar_sort,
    is_sfv_file,
)
from threading import Thread, Event, RLock
from sabnzbd.misc import (
    on_cleanup_list,
    is_sample,
    history_updated,
    change_queue_complete_action,
    run_script,
    is_none,
)
from sabnzbd.filesystem import (
    SPLITFILE_RE,
    points_into_program_dir,
    real_path,
    same_directory,
    get_unique_dir,
    move_to_path,
    make_script_path,
    clip_path,
    renamer,
    remove_dir,
    globber,
    globber_full,
    set_permissions,
    cleanup_empty_directories,
    remove_empty_parent_directories,
    fix_unix_encoding,
    sanitize_and_trim_path,
    sanitize_files,
    remove_file,
    listdir_full,
    setname_from_path,
    create_all_dirs,
    get_unique_filename,
    get_ext,
    get_filename,
    has_unwanted_extension,
    RAR_RE,
    RAR_FIRST_VOLUME_RE,
)
from sabnzbd.nzb import NzbObject
from sabnzbd.sorting import Sorter
from sabnzbd.constants import (
    REPAIR_PRIORITY,
    FORCE_PRIORITY,
    POSTPROC_QUEUE_FILE_NAME,
    POSTPROC_QUEUE_VERSION,
    JOB_ADMIN,
    Status,
    VERIFIED_FILE,
    IGNORED_MOVIE_FOLDERS,
    ONDISK_FILE,
    ONDISK_VERSION,
)
from sabnzbd.nzbparser import process_single_nzb
from sabnzbd.decorators import synchronized
import sabnzbd.emailer as emailer
import sabnzbd.config as config
import sabnzbd.cfg as cfg
import sabnzbd.notifier as notifier
import sabnzbd.utils.checkdir
import sabnzbd.deobfuscate_filenames as deobfuscate

MAX_FAST_JOB_COUNT = 3
POSTPROC_LOCK = RLock()


class PostProcessor(Thread):
    """PostProcessor thread, designed as Singleton"""

    def __init__(self):
        """Initialize PostProcessor thread"""
        super().__init__()

        # This history queue is simply used to log what active items to display in the web_ui
        self.history_queue: list[NzbObject] = []
        self.load()

        # Fast-queue for jobs already finished by DirectUnpack
        self.fast_queue: queue.Queue[Optional[NzbObject]] = queue.Queue()

        # Regular queue for jobs that might need more attention
        self.slow_queue: queue.Queue[Optional[NzbObject]] = queue.Queue()

        # Event to signal when work is available or state changes
        self.work_available = Event()

        # Load all old jobs
        for nzo in self.history_queue:
            self.process(nzo)

        # So we can always cancel external processes
        self.external_process: Optional[subprocess.Popen] = None

        # Counter to not only process fast-jobs
        self.__fast_job_count = 0

        # State variables
        self.__stop = False
        self.__busy = False
        self.paused = False

    @synchronized(POSTPROC_LOCK)
    def save(self):
        """Save postproc queue"""
        logging.info("Saving postproc queue")
        snapshot = [(nzo.nzo_id, path) for nzo in self.history_queue if (path := nzo.admin_data_file_path)]
        sabnzbd.filesystem.save_admin((POSTPROC_QUEUE_VERSION, snapshot), POSTPROC_QUEUE_FILE_NAME)

    @synchronized(POSTPROC_LOCK)
    def load(self):
        """Save postproc queue"""
        logging.info("Loading postproc queue")
        data = sabnzbd.filesystem.load_admin(POSTPROC_QUEUE_FILE_NAME)
        if data is None:
            return
        try:
            version, history_queue = data
            if version == 2:
                # A list of NzbObject
                self.history_queue = [nzo for nzo in history_queue if os.path.exists(nzo.download_path)]
            elif version == 3:
                # A list of (id, relative_path)
                for nzo_id, nzo_path in history_queue:
                    basepath, filename = os.path.split(nzo_path)
                    admin_path = os.path.join(sabnzbd.cfg.download_dir.get_path(), basepath)
                    nzo = sabnzbd.filesystem.load_data(filename, admin_path, remove=False)
                    if nzo and nzo.nzo_id == nzo_id:
                        self.history_queue.append(nzo)
            else:
                logging.warning(T("Old queue detected, use Status->Repair to convert the queue"))
        except Exception:
            logging.info("Corrupt %s file, discarding", POSTPROC_QUEUE_FILE_NAME)
            logging.info("Traceback: ", exc_info=True)

    @synchronized(POSTPROC_LOCK)
    def delete(self, nzo_id: str, del_files: bool = False):
        """Remove a job from the post processor queue"""
        for nzo in self.history_queue:
            if nzo.nzo_id == nzo_id:
                if nzo.status in (Status.FAILED, Status.COMPLETED):
                    nzo.to_be_removed = True
                elif nzo.status in (Status.DOWNLOADING, Status.QUEUED):
                    self.remove(nzo)
                    nzo.purge_data(delete_all_data=del_files)
                    logging.info("Removed job %s from postproc queue", nzo.final_name)
                    nzo.work_name = ""  # Mark as deleted job
                break

    @synchronized(POSTPROC_LOCK)
    def process(self, nzo: NzbObject):
        """Push on finished job in the queue"""
        # Make sure we return the status "Waiting"
        nzo.status = Status.QUEUED
        if nzo not in self.history_queue:
            self.history_queue.append(nzo)

        # Fast-track if it has DirectUnpacked jobs or if it's still going
        if nzo.direct_unpacker and nzo.direct_unpacker.has_work:
            self.fast_queue.put(nzo)
        else:
            self.slow_queue.put(nzo)
        self.save()
        history_updated()

        # Signal that work is available
        self.work_available.set()

    @synchronized(POSTPROC_LOCK)
    def remove(self, nzo: NzbObject):
        """Remove given nzo from the queue"""
        try:
            self.history_queue.remove(nzo)
        except Exception:
            pass
        self.save()
        history_updated()

    def stop(self):
        """Stop thread after finishing running job"""
        self.__stop = True
        # Wake up the processor thread to check stop flag
        self.work_available.set()

    def pause(self):
        """Pause post-processing"""
        self.paused = True
        logging.info("Pausing post-processing")

    def resume(self):
        """Resume post-processing"""
        self.paused = False
        logging.info("Resuming post-processing")
        # Wake up the processor thread
        self.work_available.set()

    @synchronized(POSTPROC_LOCK)
    def cancel_pp(self, nzo_ids: list[str]) -> Optional[bool]:
        """Abort Direct Unpack and change the status, so that the PP is canceled"""
        result = None
        for nzo in self.history_queue:
            if nzo.nzo_id in nzo_ids:
                nzo.abort_direct_unpacker()
                sabnzbd.par2repair.cancel(nzo)
                if nzo.rar_cancellation:
                    nzo.rar_cancellation.cancel()
                if nzo.pp_active:
                    nzo.pp_active = False
                    try:
                        # Try to kill any external running process
                        self.external_process.kill()
                        logging.info("Killed external process %s", self.external_process.args[0])
                    except Exception:
                        pass
                result = True
        return result

    def empty(self) -> bool:
        """Return True if pp queue is empty"""
        return self.slow_queue.empty() and self.fast_queue.empty() and not self.__busy

    @synchronized(POSTPROC_LOCK)
    def get_queue(
        self,
        search: Optional[str] = None,
        categories: Optional[list[str]] = None,
        statuses: Optional[list[str]] = None,
        nzo_ids: Optional[list[str]] = None,
    ) -> list[NzbObject]:
        """Return list of NZOs that still need to be processed.
        Optionally filtered by the search terms"""
        re_search = None
        if isinstance(search, str):
            # Replace * with .* and ' ' with .
            search_text = search.strip().replace("*", ".*").replace(" ", ".*") + ".*?"
            try:
                re_search = re.compile(search_text, re.I)
            except Exception:
                logging.error(T("Failed to compile regex for search term: %s"), search_text)

        filtered_queue = []
        for nzo in self.history_queue:
            if not nzo.work_name:
                continue
            if re_search and not re_search.search(nzo.final_name):
                continue
            if categories and nzo.cat not in categories:
                continue
            if statuses and nzo.status not in statuses:
                continue
            if nzo_ids and nzo.nzo_id not in nzo_ids:
                continue
            filtered_queue.append(nzo)
        return filtered_queue

    @synchronized(POSTPROC_LOCK)
    def get_path(self, nzo_id: str) -> Optional[str]:
        """Return download path for given nzo_id or None when not found"""
        for nzo in self.history_queue:
            if nzo.nzo_id == nzo_id:
                return nzo.download_path
        return None

    def run(self):
        """Postprocessor loop"""
        # Start looping
        check_eoq = False
        while not self.__stop:
            self.__busy = False

            # Set NzbObject object to None so references from this thread do not keep the
            # object alive until the next job is added to post-processing (see #1628)
            nzo = None

            # Wait for work to be available (no timeout!)
            self.work_available.wait()

            # Check if we should stop
            if self.__stop:
                break

            # If paused, clear event and wait for resume
            if self.paused:
                self.work_available.clear()
                continue

            # Something in the fast queue?
            try:
                # Every few fast-jobs we should allow a
                # slow job so that they don't wait forever
                if self.__fast_job_count >= MAX_FAST_JOB_COUNT and self.slow_queue.qsize():
                    raise queue.Empty

                nzo = self.fast_queue.get_nowait()
                self.__fast_job_count += 1
            except queue.Empty:
                # Try the slow queue
                try:
                    nzo = self.slow_queue.get_nowait()
                    # Reset fast-counter
                    self.__fast_job_count = 0
                except queue.Empty:
                    # No fast or slow jobs, better luck next loop!
                    if check_eoq and self.fast_queue.empty() and self.slow_queue.empty():
                        handle_empty_queue()
                        check_eoq = False
                    self.work_available.clear()
                    continue

            # Job was already deleted.
            if not nzo.work_name:
                check_eoq = True
                continue

            # Flag NZO as being processed
            nzo.rar_cancellation = rars.CancellationToken()
            nzo.pp_active = True

            # Pause downloader, if users wants that
            if cfg.pause_on_post_processing():
                sabnzbd.Downloader.wait_for_postproc()

            self.__busy = True

            process_job(nzo)

            if nzo.to_be_removed:
                with sabnzbd.db_pool.connection() as history_db:
                    history_db.remove(nzo.nzo_id)
                nzo.purge_data()

            # Processing done
            nzo.pp_active = False

            self.remove(nzo)
            self.external_process = None
            check_eoq = True

            # Allow download to proceed if it was paused for post-processing
            sabnzbd.Downloader.resume_from_postproc()


def process_job(nzo: NzbObject) -> bool:
    """Process one job"""
    start = time.time()

    # keep track of whether we can continue
    all_ok = True
    # keep track of par problems
    par_error = False
    # Signal the job went back to the queue for more par2 files
    re_add = False
    # keep track of any unpacking errors
    unpack_error = False
    # Signal empty download
    empty = False
    nzb_list = []
    one_folder = False
    newfiles = []
    unwanted_failed = False
    # These need to be initialized in case of a crash
    workdir_complete = ""
    tmp_workdir_complete = None
    script_log = ""
    script_line = ""

    # Get the job flags, repair/unpack can be changed during the steps, so we use local copy
    nzo.save_attribs()
    flag_repair, flag_unpack = nzo.repair, nzo.unpack

    # Normalize PP, just to be sure
    if nzo.delete:
        flag_unpack = True
    if flag_unpack:
        flag_repair = True

    # Get the NZB name
    filename = nzo.final_name

    # Download-processes can mark job as failed, skip all steps
    if nzo.fail_msg:
        all_ok = False
        par_error = True
        unpack_error = 1

    try:
        # If no files are present (except __admin__), fail the job
        if all_ok and len(globber(nzo.download_path)) < 2:
            if nzo.precheck:
                _, ratio = nzo.check_availability_ratio()
                emsg = T("Download might fail, only %s of required %s available") % (ratio, cfg.req_completion_rate())
            else:
                emsg = T("Download failed - Not on your server(s)")
                empty = True
            emsg += " - https://sabnzbd.org/not-complete"
            nzo.fail_msg = emsg
            nzo.set_unpack_info("Download", emsg)
            nzo.status = Status.FAILED
            # do not run unpacking or parity verification
            flag_repair = flag_unpack = False
            all_ok = False
            par_error = True
            unpack_error = 1

        logging.info(
            "Starting Post-Processing on %s => Repair:%s, Unpack:%s, Delete:%s, Script:%s, Cat:%s",
            filename,
            flag_repair,
            flag_unpack,
            nzo.delete,
            nzo.script,
            nzo.cat,
        )

        # Set complete dir to workdir in case we need to abort
        workdir_complete = nzo.download_path

        # Send post-processing notification
        notifier.send_notification(T("Post-processing"), nzo.final_name, "pp", nzo.cat)

        # Repair, unpack and the move to the complete folder all modify the files the
        # DirectUnpacker is reading from the download folder, so it has to be done first
        if nzo.direct_unpacker:
            nzo.direct_unpacker.wait()

        # Par processing, if enabled
        if all_ok and flag_repair:
            par_error, re_add = parring(nzo)
            if re_add:
                # Try to get more par files
                return False

        # If we don't need extra par2, we can disconnect
        if not sabnzbd.NzbQueue.actives(grabs=False) and cfg.autodisconnect():
            # This was the last job, close server connections
            sabnzbd.Downloader.disconnect()

        # Sanitize the resulting files
        sanitize_files(folder=nzo.download_path)

        # Check if user allows unsafe post-processing
        if flag_repair and cfg.safe_postproc():
            all_ok = all_ok and not par_error

        # Without par2 there is nothing to repair missing articles with, RAR sets are left to unpack
        if all_ok and not nzo.extrapars and cfg.safe_postproc() and is_missing_more_than_cleanup(nzo):
            _, rars, _, _, _ = build_filelists(nzo.download_path, extra_dirs=nzo.sub_directories())
            if not (flag_unpack and rars):
                emsg = T("Download failed - Not on your server(s)") + " - https://sabnzbd.org/not-complete"
                nzo.fail_msg = emsg
                nzo.set_unpack_info("Download", emsg)
                nzo.status = Status.FAILED
                all_ok = False
                par_error = True

        if all_ok:
            # Fix encodings
            fix_unix_encoding(nzo.download_path)

            if nzo.direct_unpacker:
                nzo.direct_unpacker.take_over()

            # Generate extraction path, or use the one made by Direct Unpack
            tmp_workdir_complete, workdir_complete, file_sorter, one_folder, marker_file = prepare_extraction_path(nzo)

            # Run Stage 2: Unpack
            if flag_unpack:
                # Set the current nzo status to "Extracting...". Used in History
                nzo.status = Status.EXTRACTING
                logging.info("Running unpacker on %s", filename)
                unpack_error, newfiles = unpacker(nzo, tmp_workdir_complete, one_folder)
                logging.info("Unpacked files %s", newfiles)

                # Sanitize the resulting files
                newfiles = sanitize_files(filelist=newfiles)

                # Check unpacked files for unwanted extensions, the download-time check can miss files
                # hidden inside archives
                newfiles, unwanted_failed = remove_unwanted_files(nzo, newfiles, tmp_workdir_complete)
                if unwanted_failed:
                    all_ok = False
                logging.info("Finished unpack_magic on %s", filename)

            if cfg.safe_postproc():
                all_ok = all_ok and not unpack_error

            if all_ok:
                # Move any (left-over) files to destination
                nzo.status = Status.MOVING
                for path in listdir_full(nzo.download_path):
                    if JOB_ADMIN not in path:
                        new_path = path.replace(nzo.download_path, tmp_workdir_complete)
                        nzo.set_action_line(T("Moving"), get_filename(path))
                        ok, new_path = move_to_path(path, new_path, root=tmp_workdir_complete)
                        if new_path:
                            newfiles.append(new_path)
                        if not ok:
                            nzo.set_unpack_info("Unpack", T("Failed moving %s to %s") % (path, new_path))
                            all_ok = False
                            break

            # Set permissions right
            set_permissions(tmp_workdir_complete)

            if all_ok and marker_file:
                del_marker(os.path.join(tmp_workdir_complete, marker_file))
                remove_from_list(marker_file, newfiles)

            if all_ok:
                # Remove files matching the cleanup list
                newfiles = cleanup_list(newfiles, tmp_workdir_complete, skip_nzb=True)

                # Check if this is an NZB-only download, if so redirect to queue
                # except when PP was Download-only
                nzb_list = None
                if flag_repair:
                    nzb_list = process_nzb_only_download(tmp_workdir_complete, nzo)

                if nzb_list:
                    nzo.set_unpack_info("Download", T("Sent %s to queue") % nzb_list)
                    cleanup_empty_directories(tmp_workdir_complete)
                else:
                    # Full cleanup including nzb's
                    newfiles = cleanup_list(newfiles, tmp_workdir_complete, skip_nzb=False)

        # No further processing for NZB-only downloads
        if not nzb_list:
            script_ret = 0
            script_error = False

            # Run deobfuscation only on verified jobs, including jobs that only failed on unwanted files,
            # so extensions revealed by deobfuscation are still removed from the failed result
            if all_ok or (unwanted_failed and not unpack_error):
                # Use par2 files to deobfuscate unpacked file names
                # Only if we also run cleanup, so not to process the "regular" par2 files
                if nzo.delete and cfg.process_unpacked_par2():
                    newfiles = deobfuscate.recover_par2_names(newfiles)

                if cfg.deobfuscate_final_filenames():
                    # Deobfuscate the filenames
                    logging.info("Running deobfuscate")
                    newfiles = deobfuscate.deobfuscate(nzo, newfiles, nzo.final_name)
                    # Deobfuscate the subtitles
                    deobfuscate.deobfuscate_subtitles(nzo, newfiles)

            # Check again for unwanted extensions, deobfuscation can reveal extensions the check after
            # unpack could not see. Must run before the folder gets its final (or failed) name.
            newfiles, deobfuscated_unwanted_failed = remove_unwanted_files(nzo, newfiles, tmp_workdir_complete)
            if deobfuscated_unwanted_failed:
                all_ok = False
                unwanted_failed = True

            # Give destination its final name
            if cfg.folder_rename() and tmp_workdir_complete and not one_folder:
                if not all_ok:
                    # Rename failed folders so they are easy to recognize
                    workdir_complete = tmp_workdir_complete.replace("_UNPACK_", "_FAILED_")
                    workdir_complete = get_unique_dir(workdir_complete, create_dir=False)

                try:
                    newfiles = rename_and_collapse_folder(tmp_workdir_complete, workdir_complete, newfiles)
                except Exception:
                    logging.error(
                        T('Error renaming "%s" to "%s"'),
                        clip_path(tmp_workdir_complete),
                        clip_path(workdir_complete),
                    )
                    logging.info("Traceback: ", exc_info=True)
                    workdir_complete = tmp_workdir_complete
                    # Better disable sorting because filenames are all off now
                    file_sorter.sorter_active = False

            if empty or unwanted_failed:
                job_result = -1
            else:
                job_result = int(par_error) + int(bool(unpack_error)) * 2

            if cfg.ignore_samples():
                remove_samples(workdir_complete)

            # TV/Movie/Date Renaming code part 2 - rename and move files to parent folder
            if all_ok and file_sorter.sorter_active:
                if newfiles:
                    workdir_complete, ok, newfiles = file_sorter.rename(newfiles, workdir_complete)
                    if not ok:
                        nzo.set_unpack_info("Unpack", T("Failed to move files"))
                        nzo.fail_msg = T("Failed to move files")
                        all_ok = False

            # Always run the user script, even for failed jobs (see #3336)
            # The script receives job_result indicating success/failure
            if script_path := make_script_path(nzo.script):
                # Set the current nzo status to "Ext Script...". Used in History
                nzo.status = Status.RUNNING
                nzo.set_action_line(T("Running script"), nzo.script)
                nzo.set_unpack_info("Script", T("Running user script %s") % nzo.script, unique=True)
                script_log, script_ret = external_processing(script_path, nzo, workdir_complete, job_result, newfiles)

                # Format output depending on return status
                script_line = get_last_line(script_log)
                if script_ret:
                    if script_line:
                        script_line = "Exit(%s): %s " % (script_ret, script_line)
                    else:
                        script_line = T("Script exit code is %s") % script_ret
                elif not script_line:
                    script_line = T("Ran %s") % nzo.script
                nzo.set_unpack_info("Script", script_line, unique=True)

                # Maybe bad script result should fail job
                if script_ret and cfg.script_can_fail():
                    script_error = True
                    all_ok = False
                    nzo.fail_msg = script_line

            # Email the results
            if cfg.email_endjob():
                if cfg.email_endjob() == 1 or (
                    cfg.email_endjob() == 2 and (unpack_error or par_error or script_error or unwanted_failed)
                ):
                    emailer.endjob(
                        nzo.final_name,
                        nzo.cat,
                        all_ok,
                        workdir_complete,
                        nzo.bytes_downloaded,
                        nzo.fail_msg,
                        nzo.unpack_info,
                        nzo.script,
                        script_log,
                        script_ret,
                    )

        # Cleanup again, including NZB files
        if all_ok and os.path.isdir(workdir_complete):
            cleanup_list(newfiles, workdir_complete, skip_nzb=False)

        # Force error for empty result
        all_ok = all_ok and not empty

        # See if we need to start an alternative or remove the duplicates
        sabnzbd.NzbQueue.handle_duplicate_alternatives(nzo, all_ok)

    except Exception:
        logging.error(T("Post Processing Failed for %s (%s)"), filename, T("see logfile"))
        logging.info("Traceback: ", exc_info=True)

        nzo.fail_msg = T("Post-processing was aborted")
        notifier.send_notification(T("Download Failed"), filename, "failed", nzo.cat)
        nzo.status = Status.FAILED
        par_error = True
        all_ok = False

        if cfg.email_endjob():
            emailer.endjob(
                nzo.final_name,
                nzo.cat,
                all_ok,
                clip_path(workdir_complete),
                nzo.bytes_downloaded,
                nzo.fail_msg,
                nzo.unpack_info,
                "",
                "",
                0,
            )

    finally:
        if not re_add:
            sabnzbd.par2repair.discard(nzo)

    workdir_notifcation_action = workdir_complete
    if all_ok:
        # If the folder only contains one file OR folder, have that as the path
        # Be aware that series/generic/date sorting may move a single file into a folder containing other files
        workdir_complete = one_file_or_folder(workdir_complete)
        workdir_complete = os.path.normpath(workdir_complete)

    # Clean up the NZO data
    try:
        nzo.purge_data(delete_all_data=all_ok)
    except Exception:
        logging.error(T("Cleanup of %s failed."), nzo.final_name)
        logging.info("Traceback: ", exc_info=True)

    # Use automatic retry link on par2 errors and encrypted/bad RARs
    if par_error or unpack_error in (2, 3):
        try_alt_nzb(nzo)

    # Check if it was aborted
    if not nzo.pp_active:
        nzo.fail_msg = T("Post-processing was aborted")
        all_ok = False

    # Show final status in history
    if all_ok:
        notifier.send_notification(
            T("Download Completed"),
            filename,
            "complete",
            nzo.cat,
            {"open_folder": clip_path(workdir_notifcation_action)},
        )
        nzo.status = Status.COMPLETED
        nzo.fail_msg = ""
    else:
        notifier.send_notification(T("Download Failed"), filename, "failed", nzo.cat)
        nzo.status = Status.FAILED

    # Log the overall time taken for postprocessing
    postproc_time = int(time.time() - start)

    with sabnzbd.db_pool.connection() as history_db:
        # Add the nzo to the database. Only the path, script and time taken is passed
        # Other information is obtained from the nzo
        history_db.add_history_db(nzo, workdir_complete, postproc_time, script_log, script_line)
        # Purge items
        history_db.auto_history_purge()

    history_updated()
    return True


def get_complete_directory(nzo: NzbObject) -> tuple[str, Sorter, bool]:
    """Get the complete directory for a nzo.
    Seperated so the Assembler can check for a category override."""
    create_job_dir = True

    # Determine category directory
    catdir = config.get_category(nzo.cat).dir()
    if not catdir:
        # Fall back to Default if undefined at category-level
        catdir = config.get_category().dir()

    # Check whether the creation of job directories has been disabled
    if catdir.endswith("*"):
        catdir = catdir[:-1]
        create_job_dir = False

    complete_dir = real_path(cfg.complete_dir.get_path(), catdir)

    # Initialize the sorter and let it construct a path for the Complete directory
    file_sorter = Sorter(
        nzo,
        nzo.final_name,
        complete_dir,
        nzo.cat,
    )
    if file_sorter.sorter_active:
        complete_dir = file_sorter.get_final_path()
        # Sorting overrides the per-category job directory creation setting
        create_job_dir = True

    complete_dir = sanitize_and_trim_path(complete_dir)

    return complete_dir, file_sorter, create_job_dir


def prepare_extraction_path(nzo: NzbObject) -> tuple[str, str, Sorter, bool, Optional[str]]:
    """Based on the information that we have, generate
    the extraction path and create the directory, once per job.
    Separated so it can be called from DirectUnpacker
    """
    if nzo.unpack_dir_info:
        return nzo.unpack_dir_info

    complete_dir, file_sorter, create_job_dir = get_complete_directory(nzo)
    marker_file = None

    # Checked again here, as links could have changed or sorting could lead there
    if points_into_program_dir(complete_dir, without_job_folder=not create_job_dir):
        logging.error(T("Folder %s is inside the program folder, this is not allowed"), clip_path(complete_dir))
        raise IOError

    # Values from the job may never make sorting leave the folder it started in
    if (
        file_sorter.sorter_active
        and not file_sorter.has_absolute_sort_string()
        and not same_directory(file_sorter.original_path, complete_dir)
    ):
        logging.error(T("Folder %s is outside the Complete folder, this is not allowed"), clip_path(complete_dir))
        raise IOError

    if not create_job_dir:
        workdir_complete = create_all_dirs(complete_dir, apply_permissions=True)
    else:
        workdir_complete = get_unique_dir(os.path.join(complete_dir, nzo.final_name), create_dir=True)
        marker_file = set_marker(workdir_complete)

    if not workdir_complete or not os.path.exists(workdir_complete):
        logging.error(T("Cannot create final folder %s") % os.path.join(complete_dir, nzo.final_name))
        raise IOError

    if create_job_dir and cfg.folder_rename():
        prefixed_path = prefix(workdir_complete, "_UNPACK_")
        tmp_workdir_complete = get_unique_dir(prefix(workdir_complete, "_UNPACK_"), create_dir=False)

        try:
            renamer(workdir_complete, tmp_workdir_complete)
        except Exception:
            pass  # On failure, just use the original name

        # Is the unique path different? Then we also need to modify the final path
        if prefixed_path != tmp_workdir_complete:
            # The unique path adds an "extension"
            workdir_complete = workdir_complete + get_ext(tmp_workdir_complete)
    else:
        tmp_workdir_complete = workdir_complete

    nzo.unpack_dir_info = (tmp_workdir_complete, workdir_complete, file_sorter, not create_job_dir, marker_file)
    return nzo.unpack_dir_info


def parring(nzo: NzbObject) -> tuple[bool, bool]:
    """Perform par processing. Returns: (par_error, re_add)"""
    logging.info("Starting verification and repair of %s", nzo.final_name)
    par_error = False
    re_add = False

    # Get verification status of sets
    verified = sabnzbd.filesystem.load_data(VERIFIED_FILE, nzo.admin_path, remove=False) or {}
    logging.debug("Verified sets: %s", verified)

    # If all were verified successfully, we skip the rest of the checks
    if verified and all(verified.values()):
        logging.info("Skipping verification and repair, all sets previously verified: %s", verified)
        return par_error, re_add

    # Combine the per-article crc32s into a whole-file crc32 for the quick-check and SFV-check below
    # Done here rather than while assembling because crc32_combine is order-dependent and articles can
    # be written to disk out of order
    for nzf in nzo.finished_files:
        nzf.finalize_crc32()

    if nzo.extrapars:
        # Need to make a copy because it can change during iteration
        for setname in list(nzo.extrapars):
            # We do not care about repairing samples
            if cfg.ignore_samples() and is_sample(setname.lower()):
                logging.info("Skipping verification and repair of %s because it looks like a sample", setname)
                continue

            # Skip sets that were already tried
            if not verified.get(setname, False):
                logging.info("Running verification and repair on set %s", setname)
                need_re_add, res = par2_repair(nzo, setname)
                re_add = re_add or need_re_add
                verified[setname] = res

                # Update the general repair-state
                par_error = par_error or not res
            else:
                logging.info("Skipping verification and repair of %s as it was previously verified", setname)

    # Skip other checks and RAR-rename if there was a par2 problem
    if not par_error:
        # If there's no RAR's, they might be super-obfuscated
        # This can happen even if par2 is present, it is always performed
        # so that in the next section the try_rar_check can be used if no
        # par2 check was performed in the previous part
        _, rars, _, _, _ = build_filelists(nzo.download_path, check_signature=False, extra_dirs=nzo.sub_directories())
        if not rars or rar_sets_missing_first_volume(rars):
            # Returns number of renamed RAR's
            rar_renamer(nzo)

        # Try non-par2 checks if no par2 was available (empty) and they were not tried before ("" set to True)
        if not any(verified.values()):
            # No par2-sets found, skipped if already tried before
            logging.info("No par2 sets for %s", nzo.final_name)
            nzo.set_unpack_info("Repair", T("[%s] No par2 sets") % nzo.final_name)

            # Try SFV-based verification and rename
            sfv_check_result = None
            if cfg.sfv_check() and not verified.get("", False):
                sfv_check_result = try_sfv_check(nzo)
                par_error = sfv_check_result is False

            # If no luck with SFV, do RAR-check
            if sfv_check_result is None:
                # Check for RAR's with a sensible extension
                _, rars, _, _, _ = build_filelists(
                    nzo.download_path, check_signature=False, extra_dirs=nzo.sub_directories()
                )
                if rars:
                    par_error = not try_rar_check(nzo, rars)

            # Save that we already tried SFV/RAR-verification
            verified[""] = not par_error

    if re_add:
        logging.info("Re-added %s to queue", nzo.final_name)

        # need to reset the status so the processing happens again
        if nzo.priority != FORCE_PRIORITY:
            nzo.priority = REPAIR_PRIORITY
        nzo.status = Status.FETCHING
        nzo.fail_msg = ""

        sabnzbd.NzbQueue.add(nzo)
        sabnzbd.Downloader.resume_from_postproc()

    logging.debug("Verified sets: %s", verified)
    sabnzbd.filesystem.save_data(verified, VERIFIED_FILE, nzo.admin_path)

    if on_disk_data := nzo.on_disk():
        sabnzbd.filesystem.save_data((ONDISK_VERSION, on_disk_data), ONDISK_FILE, nzo.admin_path)

    logging.info("Verification and repair finished for %s", nzo.final_name)
    return par_error, re_add


def try_sfv_check(nzo: NzbObject) -> Optional[bool]:
    """Attempt to verify set using SFV file
    Return None if no SFV-sets, True/False based on verification
    """
    # Get list of SFV names
    sfvs = globber_full(nzo.download_path, "*.sfv")

    # If no files named *.sfv, lets search for obfuscated SFV files
    if not sfvs:
        files = globber_full(nzo.download_path, "*")
        for file in files:
            if is_sfv_file(file):
                logging.debug("Found and will use obfuscated SFV file: %s", file)
                sfvs.append(file)
        if not sfvs:
            # still no SFV, so:
            return None

    result = sfv_check(sfvs, nzo)
    if not result:
        print_sfv = [get_filename(sfv) for sfv in sfvs]
        fail_msg = T('Some files failed to verify against "%s"') % "; ".join(print_sfv)
        nzo.set_unpack_info("Repair", fail_msg)
        nzo.status = Status.FAILED
        nzo.fail_msg = fail_msg
        return False

    # Success
    nzo.set_unpack_info("Repair", T("Verified successfully using SFV files"))
    return True


def try_rar_check(nzo: NzbObject, rar_files: list[str]) -> bool:
    """Attempt to verify set using the RARs
    Return True if verified, False when failed
    When setname is '', all RAR files will be used, otherwise only the matching one
    If no RAR's are found, returns True
    """
    # Sort for better processing
    rar_files.sort(key=functools.cmp_to_key(rar_sort))

    # Test
    if rar_files:
        setname = setname_from_path(rar_files[0])
        nzo.status = Status.VERIFYING
        nzo.set_unpack_info("Repair", T("Trying RAR-based verification"), setname)
        nzo.set_action_line(T("Trying RAR-based verification"), "...")
        try:
            # Will throw exception if something is wrong
            with rars.RarFile(rar_files[0], cancellation=nzo.rar_cancellation) as zf:
                zf.testrar(cancellation=nzo.rar_cancellation)
            # Success!
            msg = T("RAR files verified successfully")
            nzo.set_unpack_info("Repair", msg, setname)
            logging.info(msg)
            return True
        except rars.PasswordRequired:
            # Skip if it's encrypted
            msg = T("[%s] RAR-based verification failed: %s") % (setname, T("Passworded"))
            nzo.set_unpack_info("Repair", msg)
            return True
        except rars.Cancelled:
            return False
        except (rars.Error, OSError) as e:
            nzo.fail_msg = T("RAR files failed to verify")
            msg = T("[%s] RAR-based verification failed: %s") % (setname, e)
            nzo.set_unpack_info("Repair", msg, setname)
            logging.info(msg)
            return False
    else:
        # No rar-files, so just continue
        return True


def rar_sets_missing_first_volume(rars: list[str]) -> bool:
    """Check if any RAR set, grouped by name, lacks its first volume (.rar or .part01.rar).
    This happens when every volume has a different name, so each looks like a set of its own.
    """
    all_sets = set()
    sets_with_first_volume = set()
    for rar in rars:
        rar = rar.lower()
        match = RAR_RE.search(rar)
        if not match:
            continue
        setname = rar[: match.start()]
        all_sets.add(setname)
        if RAR_FIRST_VOLUME_RE.match(match.group(1)):
            sets_with_first_volume.add(setname)
    return all_sets != sets_with_first_volume


def rename_rar_file(filename: str, setname: str, download_path: str, extension: str) -> None:
    """Rename a rar file to its setname plus the original extension"""
    new_rar_name = os.path.join(download_path, "%s.%s" % (setname, extension))
    new_rar_name = get_unique_filename(new_rar_name)
    logging.debug("Deobfuscate: Renaming %s to %s", filename, new_rar_name)
    renamer(filename, new_rar_name)


def get_rar_extension(rar_path: str) -> tuple[int, str]:
    """
    Find out volume number and original extension of a rar file. Returns -1 and "" in case of file problems
    So ... returns:     "part001.rar", ... "part005.rar"
    or old number scheme (can only happen for rar3/rar4 files): "rar", r00, ... r89
    """
    try:
        with rars.RarFile(rar_path, first_volume_only=True) as archive:
            if archive.volume_index is None:
                return -1, ""
            volume = archive.volume_index + 1
            if archive.family == rars.ArchiveFamily.RAR50_PLUS:
                return volume, "part%03d.rar" % volume
            if archive.volume_naming == rars.VolumeNaming.PART:
                return volume, "part%02d.rar" % volume
            if volume == 1:
                # 1, 2, 3, 4 resp refers to .rar, .r00, .r01, .r02 ...
                return volume, "rar"
            return volume, "r%02d" % (volume - 2)
    except (rars.Error, OSError):
        return -1, ""


def rar_renamer(nzo: NzbObject) -> int:
    """Deobfuscate rar file names: Use header and content information to give RAR-files decent names"""
    nzo.status = Status.VERIFYING
    nzo.set_unpack_info("Repair", T("Trying RAR renamer"))
    nzo.set_action_line(T("Trying RAR renamer"), "...")

    renamed_files = 0

    # This is the most important datastructure (in case of mixed obfuscated rarsets)
    rarvolnr: dict[int, dict[str, list[str]]] = {}
    # rarvolnr will contain per rar vol number the rarfilenames and their respective contents (and maybe other characteristics, like filesizes).
    # for example: rarvolnr[6]['somerandomfilename.rar']={'readme.txt', 'linux.iso'},
    # which means 'somerandomfilename.rar' has rarvolnumber 6, and contents 'readme.txt' and 'linux.iso'
    # if we find a rarfile with rarvolnumber 7, and 'linux.iso' in it, we have a match!

    # The volume number and real extension of a (obfuscated) rar file
    # so volnrext['dfakjldfalkjdfl.blabla'] = (14, 'part014.rar') or (2, 'r000')
    # Not really needed, but handy to avoid a second lookup at the renaming
    volnrext: dict[str, tuple[int, str]] = {}

    # Scan rar files in workdir, but not subdirs
    for file_to_check in os.listdir(nzo.download_path):
        file_to_check = os.path.join(nzo.download_path, file_to_check)

        # We only want rar files; guard against cbr files due to pr#3114
        if not os.path.isfile(file_to_check) or get_ext(file_to_check) == ".cbr" or not rars.is_rarfile(file_to_check):
            continue

        # if a rar file is fully encrypted, RarFile() will return an empty list:
        try:
            with rars.RarFile(file_to_check, first_volume_only=True) as zf:
                rar_contents = [info.filename for info in zf.infolist() if not info.is_dir()]
        except rars.PasswordRequired:
            rar_contents = []
        except (rars.Error, OSError) as e:
            logging.info("Skipping unreadable RAR file %s: %s", file_to_check, e)
            continue
        if not rar_contents:
            logging.info(
                "Download %s contains a fully encrypted & obfuscated rar-file: %s.",
                nzo.final_name,
                file_to_check,
            )
            # bail out
            return renamed_files

        rar_vol, new_extension = get_rar_extension(file_to_check)
        if rar_vol > 0:
            logging.debug("Detected volume-number %s from RAR-header: %s ", rar_vol, file_to_check)
            volnrext[file_to_check] = (rar_vol, new_extension)
            # Store the files inside the rar file for matching (if needed)
            rarvolnr.setdefault(rar_vol, {})[file_to_check] = rar_contents
        else:
            logging.debug("No RAR-volume-number found in %s", file_to_check)

    logging.debug("Deobfuscate: rarvolnr is: %s", rarvolnr)
    logging.debug("Deobfuscate: volnrext is: %s", volnrext)

    # Could be that there are no rar-files, we stop
    if not rarvolnr:
        return renamed_files

    numberofrarsets = max(len(rar_sets) for rar_sets in rarvolnr.values())
    logging.debug("Number of rarset is %s", numberofrarsets)

    if numberofrarsets == 1:
        # Just one obfuscated rarset ... that's easy
        logging.debug("Deobfuscate: Just one obfuscated rarset")
        for filename in volnrext:
            rename_rar_file(filename, nzo.final_name, nzo.download_path, volnrext[filename][1])
            renamed_files += 1
        return renamed_files

    # numberofrarsets bigger than 1, so a mixed rar set, so we need pre-checking

    # Sanity check of the rar set
    # Get the highest rar part number (that's the upper limit):
    highest_rar = max(rarvolnr)
    # A staircase check: number of rarsets should no go up, but stay the same or go down
    how_many_previous = 1000  # 1000 rarset mixed ... should be enough ... typical is 1, 2 or maybe 3
    # Start at part001.rar and go the highest
    for rar_set_number in range(1, highest_rar + 1):
        if rar_set_number not in rarvolnr:
            # rarset does not exist at all
            logging.warning("rarset %s is missing completely, so I can't deobfuscate.", rar_set_number)
            return 0
        # OK, it exists, now let's check it's not higher
        how_many_here = len(rarvolnr[rar_set_number])
        if how_many_here > how_many_previous:
            # this should not happen: higher number of rarset than previous number of rarset
            logging.warning("no staircase! rarset %s is higher than previous, so I can't deobfuscate.", rar_set_number)
            return 0
        how_many_previous = how_many_here

    # OK, that looked OK (a declining staircase), so we can safely proceed
    # More than one obfuscated rarset, so we must do matching based of files inside the rar files

    # Assign (random) rar set names, first come first serve basis
    rarsetname = {}  # in which rar set it should be, so rar set 'A', or 'B', or ...
    mychar = "A"
    # First things first: Assigning a rarsetname to the rar file which have volume number 1
    for base_obfuscated_filename in rarvolnr[1]:
        rarsetname[base_obfuscated_filename] = mychar + "--" + nzo.final_name
        mychar = chr(ord(mychar) + 1)
    logging.debug("Deobfuscate: rarsetname %s", rarsetname)

    # Do the matching, layer by layer (read: rarvolnumber)
    # So, all rar files with rarvolnr 1, find the contents (files inside the rar),
    # and match with rarfiles with rarvolnr 2, and put them in the correct rarset.
    # And so on, until the highest rarvolnr minus 1 matched against highest rarvolnr
    for n in range(1, highest_rar):
        logging.debug("Deobfuscate: Finding matches between rar sets %s and %s", n, n + 1)
        for base_obfuscated_filename in rarvolnr[n]:
            matchcounter = 0
            for next_obfuscated_filename in rarvolnr[n + 1]:
                # set() method with intersection (less strict): set(rarvolnr[n][base_obfuscated_filename]).intersection(set(rarvolnr[n+1][next_obfuscated_filename]))
                # check if the last filename inside the existing rar matches with the first filename in the following rar
                if rarvolnr[n][base_obfuscated_filename][-1] == rarvolnr[n + 1][next_obfuscated_filename][0]:
                    try:
                        rarsetname[next_obfuscated_filename] = rarsetname[base_obfuscated_filename]
                        matchcounter += 1
                    except KeyError:
                        logging.warning(T("No matching earlier rar file for %s"), next_obfuscated_filename)
            if matchcounter > 1:
                logging.info("Deobfuscate: more than one match, so risk on false positive matching.")

    # Do the renaming:
    for filename in rarsetname:
        rename_rar_file(filename, rarsetname[filename], nzo.download_path, volnrext[filename][1])
        renamed_files += 1

    # Done: The obfuscated rar files have now been renamed to regular formatted filenames
    return renamed_files


def handle_empty_queue():
    """Check if empty queue calls for action"""
    if not sabnzbd.NzbQueue.actives():
        sabnzbd.save_state()
        notifier.send_notification(
            "SABnzbd",
            T("Queue finished"),
            "queue_done",
            actions={"open_complete": cfg.complete_dir.get_clipped_path()},
        )

        # Perform end-of-queue script
        if not is_none(cfg.end_queue_script()):
            logging.info("Queue has finished, launching script: %s ", cfg.end_queue_script())
            run_script(cfg.end_queue_script())

        # Perform end-of-queue action when one is set
        if sabnzbd.QUEUECOMPLETEACTION:
            logging.info("Queue has finished, launching action: %s ", sabnzbd.QUEUECOMPLETEACTION)
            Thread(target=sabnzbd.QUEUECOMPLETEACTION).start()
            change_queue_complete_action(cfg.queue_complete(), new=False)

        # Trigger garbage collection and release of memory
        logging.debug("Triggering garbage collection and release of memory")
        gc.collect()
        if sabnzbd.LIBC:
            sabnzbd.LIBC.malloc_trim(0)


def cleanup_list(filelist: list[str], base_dir: str, skip_nzb: bool) -> list[str]:
    """Remove all files of the job that match the cleanup list,
    optionally ignoring the nzb extension.
    Only the tracked files are considered, so files of other jobs
    in a shared folder are left alone. Returns the remaining files.
    """
    if not cfg.cleanup_list():
        return filelist

    remaining_files = []
    removed_files = []
    for path in filelist:
        if os.path.isfile(path) and on_cleanup_list(get_filename(path), skip_nzb, os.path.relpath(path, base_dir)):
            try:
                logging.info("Removing unwanted file %s", path)
                remove_file(path)
                removed_files.append(path)
                continue
            except Exception:
                logging.error(T("Removing %s failed"), clip_path(path))
                logging.info("Traceback: ", exc_info=True)
        remaining_files.append(path)

    # Remove the directories the removed files left behind, if they are now empty
    remove_empty_parent_directories(base_dir, removed_files)
    return remaining_files


def is_missing_more_than_cleanup(nzo: NzbObject) -> bool:
    """Is the job missing anything besides articles of files the cleanup list removes anyway?
    NZB files still count, as they can be added to the queue before they are removed, and so do
    split files, as they are joined to a file that stays.
    """
    if not nzo.bytes_missing:
        return False
    cleanup_bytes = 0
    for nzf in nzo.finished_files:
        # Missing articles of par2 files are not in bytes_missing
        if nzf.is_par2:
            continue
        if nzf.write_failed:
            return True
        if not (failed_bytes := sum(article.bytes for article in nzf.decodetable if article.failed)):
            continue
        if SPLITFILE_RE.search(nzf.filename) or not on_cleanup_list(
            get_filename(nzf.filename), skip_nzb=True, relative_path=nzf.filename
        ):
            return True
        cleanup_bytes += failed_bytes
    # Jobs saved by older versions can have missing bytes without failed articles
    return nzo.bytes_missing > cleanup_bytes


def remove_unwanted_files(nzo: NzbObject, filelist: list[str], base_dir: str) -> tuple[list[str], bool]:
    """Remove all files of the job that match the unwanted extensions.
    The download-time check can be bypassed, for example by files hidden
    inside nested archives or PAR2 repair data, or by obfuscated files that
    only get their real extension during deobfuscation, so the final files
    are verified again. Only the tracked files are considered, so files of
    other jobs in a shared folder are left alone.
    The job can no longer be paused at this point, so unwanted files are
    always removed. If the configured action is to fail the job, the job is
    marked as failed. Returns the remaining files and whether the job failed.
    """
    # Skip if not configured or after an explicit user override of the unwanted extension pause
    if not cfg.unwanted_extensions() or not cfg.action_on_unwanted_extensions() or nzo.unwanted_ext == 2:
        return filelist, False

    remaining_files = []
    removed_files = []
    for path in filelist:
        if os.path.isfile(path) and has_unwanted_extension(get_filename(path)):
            try:
                logging.info("Removing unwanted file %s", path)
                remove_file(path)
                removed_files.append(path)
                continue
            except Exception:
                logging.error(T("Removing %s failed"), clip_path(path))
                logging.info("Traceback: ", exc_info=True)
        remaining_files.append(path)

    job_failed = False
    if removed_files:
        nzo.set_unpack_info("Unpack", T("Removed %s files with unwanted extensions") % len(removed_files))
        if cfg.action_on_unwanted_extensions() == 2:
            logging.debug("Unwanted extension ... failing job")
            job_failed = True
            if not nzo.fail_msg:
                nzo.fail_msg = T("Aborted, unwanted extension detected")
        # Remove the directories the removed files left behind, if they are now empty
        remove_empty_parent_directories(base_dir, removed_files)
    return remaining_files, job_failed


def prefix(path: str, pre: str) -> str:
    """Apply prefix to last part of path
    '/my/path' and 'hi_' will give '/my/hi_path'
    """
    p, d = os.path.split(path)
    return os.path.join(p, pre + d)


def process_nzb_only_download(workdir: str, nzo: NzbObject) -> Optional[list[str]]:
    """Check if this job contains only NZB files,
    if so send to queue and remove if on clean-up list
    Returns list of processed NZB's
    """
    if files := listdir_full(workdir):
        for nzb_file in files:
            if get_ext(nzb_file) != ".nzb":
                return None

        # Process all NZB files
        new_nzbname = nzo.final_name
        for nzb_file in files:
            # Determine name based on number of files
            nzb_filename = get_filename(nzb_file)
            if len(files) > 1:
                new_nzbname = f"{nzo.final_name} - {nzb_filename}"

            process_single_nzb(
                nzb_filename,
                nzb_file,
                pp=nzo.pp,
                script=nzo.script,
                cat=nzo.cat,
                url=nzo.url,
                priority=nzo.priority,
                nzbname=new_nzbname,
                dup_check=False,
            )
        return files


def one_file_or_folder(folder: str) -> str:
    """If the dir only contains one file or folder, join that file/folder onto the path"""
    if os.path.exists(folder) and os.path.isdir(folder):
        try:
            cont = os.listdir(folder)
            if len(cont) == 1:
                folder = os.path.join(folder, cont[0])
                folder = one_file_or_folder(folder)
        except OSError:
            # Can occur on paths it doesn't like, for example "C:"
            pass
    return folder


# Also matches a tag missing its closing ">", so an unclosed "<img ..." can't
# survive to be completed by markup added when rendering (XSS)
TAG_RE = re.compile(r"<[^>\n]*>?")


def get_last_line(txt: str) -> str:
    """Return last non-empty line of a text, trim to 150 max"""
    # First we remove HTML code in a basic way
    txt = TAG_RE.sub(" ", txt)

    # Then we get the last line
    lines = txt.split("\n")
    n = len(lines) - 1
    while n >= 0 and not lines[n].strip("\r\t "):
        n = n - 1

    line = lines[n].strip("\r\t ")
    if len(line) >= 150:
        line = line[:147] + "..."
    return line


def remove_samples(path: str):
    """Remove all files that match the sample pattern
    Skip deleting if it matches all files or there is only 1 file
    """
    files_to_delete = []
    nr_files = 0
    for root, _dirs, files in os.walk(path):
        for file_to_match in files:
            nr_files += 1
            full_path = os.path.join(root, file_to_match)
            if is_sample(full_path):
                files_to_delete.append(full_path)

    # Make sure we skip false-positives
    if len(files_to_delete) < nr_files:
        removed_files = []
        for sample_path in files_to_delete:
            try:
                logging.info("Removing unwanted sample file %s", sample_path)
                remove_file(sample_path)
                removed_files.append(sample_path)
            except Exception:
                logging.error(T("Removing %s failed"), clip_path(sample_path))
                logging.info("Traceback: ", exc_info=True)

        # Remove the folders the samples left behind, if they are now empty
        remove_empty_parent_directories(path, removed_files)
    else:
        logging.info("Skipping sample-removal, false-positive")


def rename_and_collapse_folder(oldpath: str, newpath: str, files: list[str]) -> list[str]:
    """Rename folder, collapsing when there's just a single subfolder
    oldpath --> newpath OR oldpath/subfolder --> newpath
    Modify list of filenames accordingly
    """
    orgpath = oldpath
    items = globber(oldpath)
    if len(items) == 1:
        folder = items[0]
        folder_path = os.path.join(oldpath, folder)
        if os.path.isdir(folder_path) and folder.lower() not in IGNORED_MOVIE_FOLDERS:
            logging.info("Collapsing %s", os.path.join(newpath, folder))
            oldpath = folder_path

    oldpath = os.path.normpath(oldpath)
    newpath = os.path.normpath(newpath)
    files = [os.path.normpath(f).replace(oldpath, newpath) for f in files]

    renamer(oldpath, newpath)
    try:
        remove_dir(orgpath)
    except Exception:
        pass
    return files


def set_marker(folder: str) -> Optional[str]:
    """Set marker file and return name"""
    if name := cfg.marker_file():
        path = os.path.join(folder, name)
        logging.debug("Create marker file %s", path)
        try:
            fp = open(path, "w")
            fp.close()
        except Exception:
            logging.info("Cannot create marker file %s", path)
            logging.info("Traceback: ", exc_info=True)
            name = None
    return name


def del_marker(path: str):
    """Remove marker file"""
    if path and os.path.exists(path):
        logging.debug("Removing marker file %s", path)
        try:
            remove_file(path)
        except Exception:
            logging.info("Cannot remove marker file %s", path)
            logging.info("Traceback: ", exc_info=True)


def remove_from_list(name: Optional[str], lst: list[str]):
    if name:
        for n in range(len(lst)):
            if lst[n].endswith(name):
                logging.debug("Popping %s", lst[n])
                lst.pop(n)
                return


def try_alt_nzb(nzo: NzbObject):
    """Try to get a new NZB if available"""
    url = nzo.nzo_info.get("failure")
    if url and cfg.new_nzb_on_failure():
        sabnzbd.urlgrabber.add_url(url, nzo.pp, nzo.script, nzo.cat, nzo.priority)
