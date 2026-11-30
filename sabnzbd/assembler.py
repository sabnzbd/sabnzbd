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
sabnzbd.assembler - threaded assembly of files
"""

import errno
import os
import queue
import logging
from collections import OrderedDict
import re
import threading
import weakref
from threading import Thread
from typing import Optional, NamedTuple
import rars
import time

import sabctools
import sabnzbd
from sabnzbd.misc import get_all_passwords, to_units
from sabnzbd.filesystem import (
    set_permissions,
    clip_path,
    has_win_device,
    diskspace_single,
    get_filename,
    has_unwanted_extension,
    get_basename,
    same_device,
)
from sabnzbd.constants import (
    Status,
    GIGI,
    ASSEMBLER_DELAY_FILL,
    ASSEMBLER_DRAIN_MARGIN,
    ASSEMBLER_MAX_DELAY,
    DOWNLOADER_TICK,
    ASSEMBLER_WRITE_INTERVAL,
    ASSEMBLER_TRIGGER_PERCENTAGE,
    ASSEMBLER_MAX_IDLE_WRITERS,
    ASSEMBLER_MAX_STREAM_WRITERS,
)
import sabnzbd.cfg as cfg
from sabnzbd.nzb import NzbFile, NzbObject, Article
import sabnzbd.par2file as par2file
from sabnzbd.postproc import get_complete_directory


class AssemblerTask(NamedTuple):
    nzo: Optional[NzbObject] = None
    nzf: Optional[NzbFile] = None
    file_done: bool = False
    allow_non_contiguous: bool = False
    direct_write: bool = False


class Assembler(Thread):
    def __init__(self):
        super().__init__()
        self.direct_write: bool = cfg.direct_write()
        self.cache_limit: int = 0
        # Total bytes required per file to trigger the assembler
        self.assembler_trigger: int = 0
        self.queue: queue.Queue[AssemblerTask] = queue.Queue()
        self.queued_lock = threading.Lock()
        self.queued_nzf: set[str] = set()
        self.queued_nzf_non_contiguous: set[str] = set()
        self.queued_next_time: dict[str, float] = {}
        self.ready_bytes_lock = threading.Lock()
        self.ready_bytes: dict[str, int] = {}
        self.writers_lock = threading.Lock()
        # Every handle still open, whether kept by recent_writers or by a pending request
        self.writers: weakref.WeakValueDictionary[str, sabctools.FileWriter] = weakref.WeakValueDictionary()
        # Keeps the most recently used handles open while nothing else holds them
        self.recent_writers: OrderedDict[str, sabctools.FileWriter] = OrderedDict()
        # The file of each handle, to mark the articles of its failed writes
        self.writer_files: weakref.WeakKeyDictionary[sabctools.FileWriter, NzbFile] = weakref.WeakKeyDictionary()

    def stop(self):
        self.queue.put(AssemblerTask())

    def new_limit(self, limit: int):
        """Called when cache limit changes"""
        self.cache_limit = limit
        self.assembler_trigger = max(1, int(self.cache_limit * ASSEMBLER_TRIGGER_PERCENTAGE))
        self.change_direct_write(cfg.direct_write())
        logging.debug("Assembler trigger=%s", to_units(self.assembler_trigger))

    def change_direct_write(self, direct_write: bool) -> None:
        self.direct_write = direct_write

    def is_busy(self) -> bool:
        """Returns True if the assembler thread has at least one NzbFile it is assembling"""
        return bool(self.queued_nzf or self.queued_nzf_non_contiguous)

    def total_ready_bytes(self) -> int:
        with self.ready_bytes_lock:
            return sum(self.ready_bytes.values())

    def file_ready_bytes(self, nzf: NzbFile) -> int:
        """Decoded bytes of this file that still have to be written to disk"""
        with self.ready_bytes_lock:
            return self.ready_bytes.get(nzf.nzf_id, 0)

    def add_ready_bytes(self, article: Article) -> None:
        """Start tracking the decoded bytes of an article that still have to be written to disk.
        Called when the data enters the article cache, so it is always counted before the cache
        can write it to disk, keeping it symmetrical with remove_ready_bytes"""
        if not article.decoded_size:
            return
        nzf_id = article.nzf.nzf_id
        with self.ready_bytes_lock:
            self.ready_bytes[nzf_id] = self.ready_bytes.get(nzf_id, 0) + article.decoded_size

    def remove_ready_bytes(self, article: Article) -> None:
        """Stop tracking an article, its data is now on disk"""
        nzf_id = article.nzf.nzf_id
        with self.ready_bytes_lock:
            # Could already be gone, for example when the file was finished or the job was removed
            if (cur := self.ready_bytes.get(nzf_id, 0) - article.decoded_size) > 0:
                self.ready_bytes[nzf_id] = cur
            else:
                self.ready_bytes.pop(nzf_id, None)

    def clear_ready_bytes(self, *nzfs: NzbFile) -> None:
        with self.ready_bytes_lock:
            for nzf in nzfs:
                self.ready_bytes.pop(nzf.nzf_id, None)
                self.queued_next_time.pop(nzf.nzf_id, None)

        # Called when a file finishes and when a job is removed, which are exactly the
        # points where the handle has to go. Post-processing reads, renames or deletes
        # the file immediately afterwards, and on Windows a file with an open handle
        # cannot be replaced even though it can be read.
        for nzf in nzfs:
            self.close_writer(nzf)

    def get_writer(self, nzf: NzbFile, stream: bool = False) -> Optional[sabctools.FileWriter]:
        """Open handle for this file, reusing the one already open where there is one.

        Opening per write costs an open and a close for every article, which at the
        article rates this is built for outweighs the write itself. Handles are kept
        instead, the ASSEMBLER_MAX_IDLE_WRITERS most recently used ones, because they
        are a limited resource shared with every socket the downloader holds. A handle
        dropped from those stays open while a pending request holds it, and is handed
        out again rather than opening the file a second time.

        A stream that would take the handles open past ASSEMBLER_MAX_STREAM_WRITERS
        gets None and decodes to memory. The assembler always gets a handle.

        A stream gets no new handle once the file or job is finished, and nothing gets
        one once the job is deleted.
        """
        with self.writers_lock:
            if (writer := self.writers.get(nzf.nzf_id)) is None:
                if stream and (nzf.deleted or nzf.nzo.removed_from_queue):
                    return None

                if nzf.nzo.status is Status.DELETED:
                    raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), nzf.filepath)

                if stream and len(self.writers) >= ASSEMBLER_MAX_STREAM_WRITERS:
                    return None

                writer = sabctools.FileWriter(nzf.filepath)
                self.writers[nzf.nzf_id] = writer
                self.writer_files[writer] = nzf

            self.recent_writers[nzf.nzf_id] = writer
            self.recent_writers.move_to_end(nzf.nzf_id)
            if len(self.recent_writers) > ASSEMBLER_MAX_IDLE_WRITERS:
                # Dropped rather than closed. Another thread may be inside a write on
                # this very handle, and closing it would turn that write into an error;
                # letting the last reference go closes it once that write returns.
                self.recent_writers.popitem(last=False)

            return writer

    def close_writer(self, nzf: NzbFile) -> None:
        """Close the handle for this file, if one is open, marking the articles of any streamed writes that failed as not on disk"""
        with self.writers_lock:
            writer = self.writers.get(nzf.nzf_id)
        if writer is None:
            return

        # Outside the lock: close waits for writes still in flight
        if self.record_failed_writes(writer, nzf):
            logging.error(T("Disk error on creating file %s"), clip_path(nzf.filepath))
        writer.close()
        self.drop_writer(nzf, writer)

    def drop_writer(self, nzf: NzbFile, writer: sabctools.FileWriter) -> None:
        """Stop handing out this handle for the file. It is not closed, another thread may still
        be writing through it; letting the last reference go closes it."""
        with self.writers_lock:
            if self.writers.get(nzf.nzf_id) is writer:
                self.recent_writers.pop(nzf.nzf_id, None)
                self.writer_files.pop(writer, None)
                self.writers.pop(nzf.nzf_id, None)

    def close_all_writers(self) -> None:
        """Release every open handle, on shutdown"""
        with self.writers_lock:
            writers = [(writer, self.writer_files.get(writer)) for writer in self.writers.values()]

        for writer, nzf in writers:
            if self.record_failed_writes(writer, nzf) and nzf is not None:
                logging.error(T("Disk error on creating file %s"), clip_path(nzf.filepath))
            writer.close()

        with self.writers_lock:
            self.recent_writers.clear()
            self.writer_files.clear()
            self.writers.clear()

    def drain_writers(self) -> None:
        """Wait for the streamed writes of every open file, marking the articles of any that failed as not on disk"""
        with self.writers_lock:
            writers = [(writer, self.writer_files.get(writer)) for writer in self.writers.values()]

        for writer, nzf in writers:
            if self.record_failed_writes(writer, nzf) and nzf is not None:
                logging.error(T("Disk error on creating file %s"), clip_path(nzf.filepath))
                # A handle refuses every write after a failed one
                self.drop_writer(nzf, writer)

    @staticmethod
    def record_failed_writes(writer: sabctools.FileWriter, nzf: Optional[NzbFile]) -> bool:
        """Wait for the streamed writes of a handle, marking the articles of any that failed as not on disk

        :returns whether any failed
        """
        try:
            writer.flush()
        except OSError:
            if nzf is not None:
                nzf.forget_failed_writes(writer.failed_ranges())
            return True
        except ValueError:
            pass
        return False

    def wait_for_writes(self, nzf: NzbFile) -> None:
        """Wait for the streamed writes of this file, marking the articles of any that failed
        as not on disk, and keeping the handle so assembling the file raises the failure"""
        with self.writers_lock:
            writer = self.writers.get(nzf.nzf_id)
        if writer is not None:
            self.record_failed_writes(writer, nzf)

    def flush_writer(self, nzf: NzbFile) -> None:
        """Wait for the streamed writes of this file, marking the articles of any that failed
        as not on disk and raising the first failure"""
        with self.writers_lock:
            writer = self.writers.get(nzf.nzf_id)
        if writer is not None and self.record_failed_writes(writer, nzf):
            self.drop_writer(nzf, writer)
            # A failure stays recorded, so flushing again raises it
            writer.flush()

    def process(
        self,
        nzo: NzbObject = None,
        nzf: Optional[NzbFile] = None,
        file_done: bool = False,
        allow_non_contiguous: bool = False,
        article: Optional[Article] = None,
    ) -> None:
        if nzf is None:
            # post-proc
            self.queue.put(AssemblerTask(nzo))
            return

        # Bytes pending being written for this nzf
        ready_bytes = self.file_ready_bytes(nzf)

        article_has_first_part = bool(article and article.lowest_partnum)
        if article_has_first_part:
            self.queued_next_time[nzf.nzf_id] = time.monotonic() + ASSEMBLER_WRITE_INTERVAL

        if not self.should_queue_nzf(
            nzf,
            article_has_first_part=article_has_first_part,
            filename_checked=nzf.filename_checked,
            import_finished=nzf.import_finished,
            file_done=file_done,
            allow_non_contiguous=allow_non_contiguous,
            ready_bytes=ready_bytes,
        ):
            return

        with self.queued_lock:
            # Recheck not already in the normal queue under lock, but always enqueue when file_done
            if not file_done and nzf.nzf_id in self.queued_nzf:
                return
            if allow_non_contiguous:
                if not file_done and nzf.nzf_id in self.queued_nzf_non_contiguous:
                    return
                self.queued_nzf_non_contiguous.add(nzf.nzf_id)
            else:
                self.queued_nzf.add(nzf.nzf_id)
            self.queued_next_time[nzf.nzf_id] = time.monotonic() + ASSEMBLER_WRITE_INTERVAL
        can_direct_write = self.direct_write and nzf.type == "yenc"
        self.queue.put(AssemblerTask(nzo, nzf, file_done, allow_non_contiguous, can_direct_write))

    def should_queue_nzf(
        self,
        nzf: NzbFile,
        *,
        article_has_first_part: bool,
        filename_checked: bool,
        import_finished: bool,
        file_done: bool,
        allow_non_contiguous: bool,
        ready_bytes: int,
    ) -> bool:
        # Always queue if done
        if file_done:
            return True
        if nzf.nzf_id in self.queued_nzf:
            return False
        # Always write
        if article_has_first_part and filename_checked and not import_finished:
            return True
        next_ready = (next_article := nzf.assembler_next_article) and (
            next_article.decoded or next_article.on_disk or next_article.failed
        )
        # Trigger every 5 seconds if next article is decoded or on_disk
        if next_ready and time.monotonic() > self.queued_next_time.get(nzf.nzf_id, 0):
            return True
        # Append
        if not self.direct_write or nzf.type != "yenc":
            return (
                next_ready
                and ready_bytes >= self.assembler_trigger
                and nzf.has_contiguous_ready_bytes(self.assembler_trigger)
            )
        # Direct Write
        if allow_non_contiguous:
            return True
        # Direct Write ready bytes trigger if next is also ready
        if next_ready and ready_bytes >= self.assembler_trigger:
            return True
        return False

    def delay(self) -> float:
        """How long the downloader should sleep before its next pass.

        Nothing until the backlog fills ASSEMBLER_DELAY_FILL of the cache, or the same
        share of the write-behind buffers is in use. Beyond that, whichever of two
        demands is greater, so either can throttle on its own.
        """
        fill = 0.0
        if (cache_limit := self.cache_limit) > 0:
            fill = self.total_ready_bytes() / cache_limit

        write_behind = sabctools.write_behind_stats()
        if write_behind["enabled"] and (buffers := write_behind["buffers"]) > 0:
            fill = max(fill, (write_behind["allocated"] - write_behind["free"]) / buffers)

        fill = min(1.0, fill)
        if fill <= ASSEMBLER_DELAY_FILL:
            return 0.0

        # Holds the download to the share of the cache still free
        backlog = (fill - ASSEMBLER_DELAY_FILL) / (1.0 - ASSEMBLER_DELAY_FILL)
        crowded = DOWNLOADER_TICK * backlog / max(1e-6, 1.0 - backlog)

        # Holds the download to what the disk drains, which the write rate only shows
        # while there is a backlog to drain, phased in as the backlog grows
        paced = 0.0
        if (write_rate := sabnzbd.WriteMonitor.throughput) and (download_rate := sabnzbd.BPSMeter.bps) > 0:
            target = write_rate * ASSEMBLER_DRAIN_MARGIN
            paced = DOWNLOADER_TICK * backlog * max(0.0, download_rate / target - 1.0)

        # A pass then takes tick + delay to fetch what it used to fetch in tick
        return min(ASSEMBLER_MAX_DELAY, max(crowded, paced))

    def run(self):
        while 1:
            # Set NzbObject and NzbFile objects to None so references
            # from this thread do not keep the objects alive (see #1628)
            nzo = nzf = None
            nzo, nzf, file_done, allow_non_contiguous, direct_write = self.queue.get()
            if not nzo:
                logging.debug("Shutting down assembler")
                # Anything still open belongs to a job that was interrupted rather than
                # finished, so it never reached clear_ready_bytes
                self.close_all_writers()
                break

            if nzf:
                # Check if enough disk space is free after each file is done
                if file_done and not sabnzbd.Downloader.paused:
                    self.diskspace_check(nzo, nzf)

                try:
                    # Prepare filepath
                    if not (filepath := nzf.prepare_filepath()):
                        logging.debug("Prepare filepath failed for file %s in job %s", nzf.filename, nzo.final_name)
                        continue

                    write_failed = False
                    try:
                        logging.debug("Decoding part of %s", filepath)
                        self.assemble(nzo, nzf, file_done, allow_non_contiguous, direct_write)
                    except ValueError:
                        # Raised by a FileWriter closed because the file or job was removed
                        if not (nzf.deleted or nzo.removed_from_queue):
                            raise
                        logging.debug("Ignoring closed file %s, already removed or in post-proc", filepath)
                    except IOError as err:
                        # If job was deleted/finished or in active post-processing, ignore error
                        if not nzo.pp_or_finished:
                            write_failed = True
                            if sabnzbd.filesystem.out_of_space(err):
                                logging.error(T("Disk full! Forcing Pause"))
                            else:
                                logging.error(T("Disk error on creating file %s"), clip_path(filepath))
                            # Log traceback
                            if sabnzbd.WINDOWS:
                                logging.info("Winerror: %s", err.winerror)
                            logging.info("Traceback: ", exc_info=True)
                            # Pause without saving
                            sabnzbd.Downloader.pause()
                        else:
                            logging.debug("Ignoring error %s for %s, already finished or in post-proc", err, filepath)
                    finally:
                        if file_done:
                            self.clear_ready_bytes(nzf)

                        if file_done:
                            if not write_failed:
                                # Clean-up admin data
                                logging.info("Decoding finished %s", filepath)
                                nzf.remove_admin()

                            # Do rar-related processing
                            if rars.is_rarfile(filepath):
                                # Check for encrypted files, unwanted extensions and add to direct unpack
                                self.check_encrypted_and_unwanted(nzo, nzf)
                                if not write_failed:
                                    nzo.add_to_direct_unpacker(nzf)

                            elif par2file.is_par2_file(filepath):
                                # Parse par2 files, cloaked or not
                                nzo.handle_par2(nzf, filepath)
                except Exception:
                    logging.error(T("Fatal error in Assembler"), exc_info=True)
                    break
                finally:
                    with self.queued_lock:
                        if allow_non_contiguous:
                            self.queued_nzf_non_contiguous.discard(nzf.nzf_id)
                        else:
                            self.queued_nzf.discard(nzf.nzf_id)
            else:
                sabnzbd.NzbQueue.remove(nzo.nzo_id, cleanup=False)
                self.clear_ready_bytes(*nzo.files_table.values())
                sabnzbd.PostProcessor.process(nzo)

    @staticmethod
    def diskspace_check(nzo: NzbObject, nzf: NzbFile):
        """Check diskspace requirements.
        If not enough space left, pause downloader and send email"""
        download_dir = diskspace_single(cfg.download_dir.get_path())
        full_dir: Optional[str] = None
        required_space = (cfg.download_free.get_float() + nzf.bytes) / GIGI
        if download_dir.free < required_space:
            full_dir = download_dir.path

        # Enough space in download_dir, check complete_dir, but only ask when a requirement
        # applies: a statvfs on a network share is slow
        if not full_dir:
            complete_free = cfg.complete_free.get_float()
            required_space = 0
            near_end = False
            if cfg.direct_unpack() and nzo.unpack:
                # We unpack while we download, so we should check every time
                # if the unpack maybe already filled up the drive
                required_space = complete_free / GIGI
            elif nzo.bytes_tried > (nzo.bytes - nzo.bytes_par2) * 0.90:
                # Since only at 100% unpack is started, continue
                # downloading until 90% complete before checking
                required_space = complete_free / GIGI
                near_end = True

            if required_space or near_end:
                complete_dir = diskspace_single(get_complete_directory(nzo)[0])
                if near_end and (nzo.unpack or not same_device(download_dir.path, complete_dir.path)):
                    # Unpacking writes a second copy of the data before the archives are removed
                    # and moving to another device copies it, so both need room for the whole job.
                    # Without unpacking on the same device the move is only a rename.
                    required_space += nzo.bytes / GIGI

                if required_space and complete_dir.free < required_space:
                    full_dir = complete_dir.path

        if full_dir:
            logging.warning(T("Too little diskspace forcing PAUSE"))
            # Pause downloader, but don't save, since the disk is almost full!
            sabnzbd.Downloader.pause()
            if cfg.fulldisk_autoresume():
                sabnzbd.Scheduler.plan_diskspace_resume(full_dir, required_space)
            sabnzbd.notifier.send_notification("SABnzbd", T("Too little diskspace forcing PAUSE"), "disk_full")
            sabnzbd.emailer.diskfull_mail()

    @staticmethod
    def assemble(nzo: NzbObject, nzf: NzbFile, file_done: bool, allow_non_contiguous: bool, direct_write: bool) -> None:
        """Assemble a NZF from its table of articles
        1) Partial write: write what we have
        2) Nothing written before: write all
        """
        load_article = sabnzbd.ArticleCache.load_article
        downloader = sabnzbd.Downloader
        decodetable = nzf.decodetable

        writer: Optional[sabctools.FileWriter] = None
        skipped: bool = False  # have any articles been skipped
        offset: int = 0  # sequential offset for append writes

        try:
            # Resume assembly from where we got to previously
            for idx in range(nzf.assembler_next_index, len(decodetable)):
                article = decodetable[idx]

                # Break if deleted during writing
                if nzo.status is Status.DELETED:
                    break

                # allow_non_contiguous is when the cache forces the assembler to write all articles, even if it leaves gaps.
                # In most cases we can stop at the first article that has not been tried, because they are requested in order.
                # However, if we are paused then always consider the whole decodetable to ensure everything possible is written.
                if allow_non_contiguous and not article.tries and not downloader.paused:
                    break

                # Skip already written articles
                if article.on_disk or article.failed:
                    if writer is not None and article.on_disk and article.decoded_size is not None:
                        # Move the append offset forward past this article, unless it was never written
                        offset += article.decoded_size
                    if not skipped:
                        with nzf.lock:
                            if nzf.assembler_next_index == idx:
                                nzf.assembler_next_index = idx + 1
                    continue

                # stop if next piece not yet decoded
                if not article.decoded:
                    # If the article was not decoded but the file
                    # is done, it is just a missing piece, so keep writing
                    if file_done:
                        continue
                    # We reach an article that was not decoded
                    if allow_non_contiguous:
                        skipped = True
                        continue
                    break

                # Could be empty in case nzo was deleted or a previous write attempt failed and the data was removed
                # from the cache but could not be written to disk.
                data = load_article(article)
                if not data:
                    logging.info("No data found when trying to write %s", article)
                    article.failed = True
                    article.crc32 = None
                    continue

                # A range that does not fit the file means wrong offsets, which can only show
                # once the size is known, so the article is not written and par2 repairs it
                if article.data_size and nzf.file_size and article.data_begin + article.data_size > nzf.file_size:
                    logging.info("Range of %s does not fit its file, not writing it", article)
                    article.failed = True
                    article.crc32 = None
                    continue

                # If required open the file
                if writer is None:
                    writer, offset, direct_write = Assembler.open(nzf, direct_write and article.can_direct_write)
                    if not direct_write and allow_non_contiguous:
                        # Can only be allow_non_contiguous if we wanted direct_write, file_done will always be queued separately
                        break

                if direct_write and article.can_direct_write:
                    offset += Assembler.write(writer, idx, nzf, article, data)
                else:
                    if direct_write and skipped and not file_done:
                        # If we have already skipped an article then need to abort, unless this is the final assemble
                        break
                    # Still only forward, but past any missing article to where this one belongs
                    if article.data_size and article.data_begin is not None and article.data_begin >= offset:
                        offset = article.data_begin
                    offset += Assembler.write(writer, idx, nzf, article, data, offset)

            if file_done:
                sabnzbd.Assembler.flush_writer(nzf)

            # Lost articles at the end leave the file short of its full size
            if file_done and cfg.direct_write():
                with nzf.file_lock:
                    if nzf.file_size and not nzf.preallocated:
                        Assembler.preallocate(nzf, writer or sabnzbd.Assembler.get_writer(nzf))
                    nzf.assembled = True

        finally:
            # Deliberately not closed here. The next articles for this file are moments
            # away, and clear_ready_bytes() closes it when the file is actually done.

            # Final steps
            if file_done:
                nzf.assembled = True

    @staticmethod
    def assemble_article(article: Article, data: bytearray) -> bool:
        """Write a single article to disk"""
        if not article.can_direct_write:
            return False
        nzf = article.nzf
        with nzf.file_lock:
            try:
                writer, _, direct_write = Assembler.open(nzf, True)
                if not direct_write:
                    return False
                Assembler.write(writer, None, nzf, article, data)
            except (OSError, ValueError):
                # nzo has probably been deleted or not enough disk space, ArticleCache tries the fallback and handles it
                return False
        return True

    @staticmethod
    def check_encrypted_and_unwanted(nzo: NzbObject, nzf: NzbFile):
        """Encryption and unwanted extension detection"""
        rar_encrypted, unwanted_file = check_encrypted_and_unwanted_files(nzo, nzf.filepath)
        if rar_encrypted:
            if cfg.pause_on_pwrar() == 1:
                logging.warning(
                    T('Paused job "%s" because of encrypted RAR file (if supplied, all passwords were tried)'),
                    nzo.final_name,
                )
                nzo.pause()
            else:
                logging.warning(
                    T('Aborted job "%s" because of encrypted RAR file (if supplied, all passwords were tried)'),
                    nzo.final_name,
                )
                nzo.fail_msg = T("Aborted, encryption detected")
                sabnzbd.NzbQueue.end_job(nzo)

        if unwanted_file:
            # Don't repeat the warning after a user override of an unwanted extension pause
            if nzo.unwanted_ext == 0:
                logging.warning(
                    T('In "%s" unwanted extension in RAR file. Unwanted file is %s '),
                    nzf.nzo.final_name,
                    unwanted_file,
                )
            logging.debug(T("Unwanted extension is in rar file %s"), nzf.filename)
            if cfg.action_on_unwanted_extensions() == 1 and nzo.unwanted_ext == 0:
                logging.debug("Unwanted extension ... pausing")
                nzo.unwanted_ext = 1
                nzo.pause()
            if cfg.action_on_unwanted_extensions() == 2:
                logging.debug("Unwanted extension ... aborting")
                nzo.fail_msg = T("Aborted, unwanted extension detected")
                sabnzbd.NzbQueue.end_job(nzo)

    @staticmethod
    def write(
        writer: sabctools.FileWriter,
        nzf_index: Optional[int],
        nzf: NzbFile,
        article: Article,
        data: bytearray,
        offset: Optional[int] = None,
    ) -> int:
        """Write data at position in a file"""
        pos = article.data_begin if offset is None else offset
        # FileWriter writes at an absolute offset and retries short writes itself, so
        # this no longer needs a loop, and no longer needs nzf.file_lock on Windows:
        # WriteFile with an OVERLAPPED offset is positional, which os.pwrite is not
        # available to provide there.
        written = writer.write(data, pos)

        if pos != article.data_begin:
            # Packed at a running offset rather than at article.data_begin
            nzf.direct_written = False
        article.on_disk = True
        sabnzbd.Assembler.remove_ready_bytes(article)
        with nzf.lock:
            # assembler_next_index is the lowest index that has not yet been written sequentially from the start of the file.
            # If this was the next required index to remain sequential, it can be incremented which allows the assembler to
            # resume without rechecking articles that are already known to be on disk.
            # If nzf_index is None, determine it now.
            if nzf_index is None:
                idx = nzf.assembler_next_index
                if idx < len(nzf.decodetable) and article == nzf.decodetable[idx]:
                    nzf_index = idx
            if nzf_index is not None and nzf.assembler_next_index == nzf_index:
                nzf.assembler_next_index += 1
        return written

    @staticmethod
    def open(nzf: NzbFile, direct_write: bool) -> tuple[sabctools.FileWriter, int, bool]:
        """Open file for nzf

         Use direct_write if requested, with a fallback to an append offset
        :returns (writer, current_offset, can_direct_write)
        """
        with nzf.file_lock:
            writer = sabnzbd.Assembler.get_writer(nzf)
            # Every write carries its own offset, so the file position is never read and
            # does not need seeking to the append point
            offset = nzf.contiguous_offset()
            if direct_write:
                direct_write = Assembler.preallocate(nzf, writer)
            return writer, offset, direct_write

    @staticmethod
    def preallocate(nzf: NzbFile, writer: sabctools.FileWriter) -> bool:
        """Size the file the first time it is opened for writes at offsets

        :returns whether writes can be placed at their offsets
        """
        if nzf.preallocated:
            return True
        with nzf.file_lock:
            if not (file_size := nzf.file_size):
                return False
            if not nzf.preallocated:
                set_permissions(nzf.filepath)
                # Read from the handle, so it cannot disagree with the file being written
                if writer.size < file_size:
                    try:
                        writer.preallocate(file_size)
                    except sabctools.SparseUnsupported:
                        logging.debug("Sparse call failed for %s", nzf.filepath)
                        cfg.direct_write.set(False)
                        return False
                # Only once the file is sized, article_sink reads this without the lock
                nzf.preallocated = True
            return True


RE_SUBS = re.compile(r"\W+sub|subs|subpack|subtitle|subtitles(?![a-z])", re.I)
SAFE_EXTS = (".mkv", ".mp4", ".avi", ".wmv", ".mpg", ".webm")


def is_cloaked(nzo: NzbObject, path: str, names: list[str]) -> bool:
    """Return True if this is likely to be a cloaked encrypted post"""
    fname = get_basename(get_filename(path.lower()))
    for name in names:
        name = get_filename(name.lower())
        name, ext = os.path.splitext(name)
        if (
            ext == ".rar"
            and fname.startswith(name)
            and (len(fname) - len(name)) < 8
            and len(names) < 3
            and not RE_SUBS.search(fname)
        ):
            # Only warn once
            if nzo.encrypted == 0:
                logging.warning(
                    T('Job "%s" is probably encrypted due to RAR with same name inside this RAR'), nzo.final_name
                )
                nzo.encrypted = 1
            return True
        elif "password" in name and ext not in SAFE_EXTS:
            # Only warn once
            if nzo.encrypted == 0:
                logging.warning(T('Job "%s" is probably encrypted: "password" in filename "%s"'), nzo.final_name, name)
                nzo.encrypted = 1
            return True
    return False


def check_encrypted_and_unwanted_files(nzo: NzbObject, filepath: str) -> tuple[bool, Optional[str]]:
    """Combines check for unwanted and encrypted files to save on CPU and IO"""
    encrypted = False
    unwanted = None

    if (cfg.unwanted_extensions() and cfg.action_on_unwanted_extensions()) or (
        nzo.encrypted == 0 and cfg.pause_on_pwrar()
    ):
        # These checks should not break the assembler
        try:
            # Rarfile freezes on Windows special names, so don't try those!
            if sabnzbd.WINDOWS and has_win_device(filepath):
                return encrypted, unwanted

            # Is it even a rarfile?
            if rars.is_rarfile(filepath):
                # Names readable without a password
                check = rars.check_password(filepath, [])
                visible_names = []
                if check.archive is not None:
                    with rars.RarFile(filepath, first_volume_only=True) as zf:
                        visible_names = [info.filename for info in zf.infolist() if not info.is_dir()]
                namelist = visible_names

                passwords = []
                if check.needs_password:
                    if nzo.encrypted == 0 and cfg.pause_on_pwrar():
                        # Load all passwords
                        passwords = [password for password in get_all_passwords(nzo) if password]
                    elif nzo.correct_password:
                        # RARs using header encryption require the password to decrypt the file list
                        passwords = [nzo.correct_password]
                if passwords:
                    # Test if any of the passwords work
                    check = rars.check_password(filepath, passwords)
                    if not namelist and check.archive is not None:
                        with rars.RarFile(filepath, password=check.correct, first_volume_only=True) as zf:
                            namelist = [info.filename for info in zf.infolist() if not info.is_dir()]

                # Check for encryption
                if (
                    nzo.encrypted == 0
                    and cfg.pause_on_pwrar()
                    and (check.needs_password or is_cloaked(nzo, filepath, visible_names))
                ):
                    # Cloaked job?
                    if is_cloaked(nzo, filepath, visible_names):
                        encrypted = True
                    elif not passwords:
                        # Only error when no password was set
                        nzo.encrypted = 1
                        encrypted = True
                    elif password_hit := check.correct or next(iter(check.undetermined), None):
                        # Record the successful password
                        nzo.correct_password = password_hit
                        # Don't check other files
                        if check.correct:
                            logging.info('Password "%s" matches for job "%s"', password_hit, nzo.final_name)
                        else:
                            logging.info(
                                'Password "%s" could not be verified for job "%s"', password_hit, nzo.final_name
                            )
                        nzo.encrypted = -1
                        encrypted = False
                    else:
                        # Encrypted and none of them worked
                        nzo.encrypted = 1
                        encrypted = True

                # Check for unwanted extensions
                if cfg.unwanted_extensions() and cfg.action_on_unwanted_extensions():
                    for somefile in namelist:
                        logging.debug("File contains: %s", somefile)
                        if has_unwanted_extension(somefile):
                            logging.debug("Unwanted file %s", somefile)
                            unwanted = somefile
        except (rars.Error, OSError) as e:
            logging.info("Error during inspection of RAR-file %s: %s", filepath, e)
        except Exception as e:
            # Malformed metadata can raise non-rarfile.Error (e.g. ValueError on a bad seek);
            # must not crash the assembler
            logging.info("Unexpected error during inspection of RAR-file %s: %s", filepath, e)

    return encrypted, unwanted
