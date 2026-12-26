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
sabnzbd.par2repair - verify and repair par2 sets in-process
"""

import logging
import os
import sys
import time
from typing import Iterator, Optional

import sabctools

import sabnzbd
import sabnzbd.cfg as cfg
from sabnzbd.constants import GIGI, MEBI, PAR2_MINIMUM_MEMORY, PAR2_RESERVED_MEMORY, Status
from sabnzbd.encoding import correct_unknown_encoding
from sabnzbd.filesystem import get_ext, get_filename, globber, globber_full
from sabnzbd.misc import format_time_string, get_cpus, get_memory
from sabnzbd.nzb.file import NzbFile
from sabnzbd.nzb.object import NzbObject


def memory_limit() -> int:
    """Bytes par2 may use for its output buffers"""
    memory = get_memory()
    limit = (memory or int(512 * MEBI)) // 4
    if memory:
        limit = min(limit, max(0, memory - PAR2_RESERVED_MEMORY - cfg.cache_limit.get_int()))
    if sys.maxsize <= 2**32:
        limit = min(limit, int(GIGI))
    return max(limit, PAR2_MINIMUM_MEMORY)


class RepairSession:
    """A par2 set being verified and repaired, and the repairer working on it."""

    def __init__(self, nzo: NzbObject, setname: str, parfile: str):
        self.nzo = nzo
        self.setname = setname
        self.parfile = parfile
        self.repairer: Optional[sabctools.Par2Repairer] = None

        # Absolute paths already handed to par2, so a re-add only loads what is new
        self.loaded_parfiles: set[str] = set()
        self.verified = False

        # Blocks par2 took from each file it scanned
        self.blocks_from: dict[str, int] = {}

        # Files whose damaged ranges par2 was given for the next repair
        self.damaged_range_files: list[str] = []

        # Progress bookkeeping, reset per stage
        self.stage_start = time.time()
        self.last_percent = -1
        self.files_seen = 0
        self.file_count = 0

    def open(self) -> sabctools.Par2Result:
        """Create the repairer and read the par2 packets."""
        basepath = os.path.dirname(self.parfile)

        # Files par2 may scan to find renamed or obfuscated members of the set, leaving out
        # those another set of the job describes
        if len(self.nzo.extrapars) == 1 or len(globber(basepath, self.setname + "*")) < 2:
            candidates = globber_full(basepath, "*")
        else:
            candidates = globber_full(basepath, self.setname + "*")
        claimed = _other_sets_files(self.nzo, self.setname)
        extrafiles = [
            path
            for path in candidates
            if os.path.isfile(path) and get_ext(path) != ".par2" and os.path.normcase(path) not in claimed
        ]

        threads = cfg.par2_threads()
        cpus = get_cpus()
        if not threads and cpus:
            threads = max(1, cpus - 1)
        self.repairer = sabctools.Par2Repairer(
            self.parfile,
            extrafiles=extrafiles,
            basepath=basepath,
            memory_limit=memory_limit(),
            threads=threads,
            file_threads=cfg.par2_file_threads(),
        )
        self.repairer.progress_callback = self._on_progress
        self.repairer.file_done_callback = self._on_file_done
        self.repairer.error_callback = self._on_error
        self.repairer.warning_callback = self._on_warning

        self.loaded_parfiles.add(os.path.abspath(self.parfile))

        self.stage_start = time.time()
        result = self.repairer.load(volumes=False)
        if result == sabctools.Par2Result.SUCCESS:
            try:
                self.add_parfiles(parfile_paths(self.nzo))
            except sabctools.Par2Error:
                logging.info("Could not load the other par2 files of %s", self.setname, exc_info=True)
            logging.info(
                "Loaded par2 set %s: %s recoverable files, %s source blocks, %s recovery blocks (%s)",
                self.setname,
                self.repairer.recoverable_file_count,
                self.repairer.source_block_count,
                self.repairer.recovery_block_count,
                self.repairer.creator or "creator unknown",
            )
        return result

    def add_parfiles(self, paths: list[str]) -> int:
        """Feed newly downloaded par2 files in without re-verifying.

        Returns the recovery block count afterwards.
        """
        fresh = []
        for path in paths:
            absolute = os.path.abspath(path)
            if absolute not in self.loaded_parfiles and os.path.exists(absolute):
                fresh.append(absolute)

        if not fresh:
            return self.repairer.recovery_block_count

        blocks = self.repairer.load_more(fresh)
        self.loaded_parfiles.update(fresh)
        logging.info(
            "Added %s par2 file(s) to set %s, now %s recovery blocks",
            len(fresh),
            self.setname,
            blocks,
        )
        return blocks

    def close(self):
        """Drop the repairer. Any in-flight verify or repair is asked to stop first."""
        if self.repairer is not None:
            self.repairer.cancel()
            self.repairer.progress_callback = None
            self.repairer.file_done_callback = None
            self.repairer = None

    def truncate_to_par2_sizes(self):
        """Cut the files this job downloaded back to the size the par2 set records"""
        for entry, nzf in _downloaded_files(self.nzo, self.repairer.files):
            path = entry["target"]
            if not os.path.isfile(path):
                continue
            size, wanted = os.path.getsize(path), entry["size"]
            if size <= wanted:
                continue
            # Only what lies past the data of every article can be cut off
            if any(
                article.on_disk
                and article.data_begin is not None
                and article.data_begin + (article.data_size or 0) > wanted
                for article in nzf.decodetable
            ):
                continue
            try:
                os.truncate(path, wanted)
            except OSError:
                logging.debug("Could not truncate %s", path, exc_info=True)
                continue
            logging.debug("Truncated %s from %s to %s bytes, the size the par2 set records", path, size, wanted)

    def apply_known_blocks(self):
        """Hand par2 the blocks the download already vouched for, and the bytes it knows
        to be damaged, if enabled"""
        self.damaged_range_files = []
        try:
            known = article_backed_blocks(self.nzo, self.repairer)
            damaged = article_damaged_ranges(self.nzo, self.repairer)
            self.repairer.set_known_blocks(known)
            self.repairer.set_damaged_ranges(damaged)
        except Exception:
            logging.info("Could not use article checksums for %s, verifying in full", self.setname, exc_info=True)
            return

        targets = {entry["name"]: entry["target"] for entry in self.repairer.files}
        self.damaged_range_files = [targets[name] for name in damaged]
        if known:
            logging.info(
                "Quick verify: %s of %s files in set %s covered by verified articles",
                len(known),
                self.repairer.recoverable_file_count,
                self.setname,
            )
        if damaged:
            logging.info("Damaged ranges of %s files in set %s known from their articles", len(damaged), self.setname)

    def verify(self) -> sabctools.Par2Result:
        self.nzo.status = Status.VERIFYING
        self.stage_start = time.time()
        self.last_percent = -1
        self.files_seen = 0
        self.file_count = self.repairer.recoverable_file_count

        result = self.repairer.verify()
        self.verified = result in (
            sabctools.Par2Result.SUCCESS,
            sabctools.Par2Result.REPAIR_POSSIBLE,
            sabctools.Par2Result.REPAIR_NOT_POSSIBLE,
        )

        elapsed = format_time_string(time.time() - self.stage_start)
        if result == sabctools.Par2Result.SUCCESS:
            self.nzo.set_unpack_info("Repair", T("[%s] Verified in %s, all files correct") % (self.setname, elapsed))
            logging.info(
                "Verified %s in %s, all files correct (%s file(s) taken from article checksums)",
                self.setname,
                elapsed,
                self.repairer.quick_verified_files,
            )
        else:
            self.nzo.set_unpack_info("Repair", T("[%s] Verified in %s, repair is required") % (self.setname, elapsed))
            logging.info(
                "Verified %s in %s, repair required: %s damaged, %s missing, %s renamed, %s of %s blocks missing, "
                "%s recovery blocks needed",
                self.setname,
                elapsed,
                self.repairer.damaged_file_count,
                self.repairer.missing_file_count,
                self.repairer.renamed_file_count,
                self.repairer.missing_block_count,
                self.repairer.source_block_count,
                self.repairer.recovery_blocks_needed,
            )
        return result

    def repair(self) -> sabctools.Par2Result:
        self.nzo.status = Status.REPAIRING
        self.stage_start = time.time()
        self.last_percent = -1
        self.file_count = self.repairer.recoverable_file_count
        self.nzo.set_action_line(T("Repairing"), "%2d%%" % 0)

        # repair() clears the renames
        renames = self.repairer.renames
        targets = [entry["target"] for entry in self.repairer.files]

        result = self.repairer.repair()

        if renames:
            # renamed_file() wants {new_name: old_name}, relative to the download folder
            base = self.nzo.download_path
            self.nzo.renamed_file(
                {os.path.relpath(new, base): os.path.relpath(old, base) for old, new in renames.items()}
            )

        # The pass over the repaired files found what damaged ranges left out, so the
        # articles of these files are not trusted again
        if result == sabctools.Par2Result.REPAIR_FAILED and self.damaged_range_files:
            self.nzo.par2_rewritten.update(self.damaged_range_files)

        if result == sabctools.Par2Result.SUCCESS:
            self.nzo.par2_rewritten.update(targets)
            elapsed = format_time_string(time.time() - self.stage_start)
            self.nzo.set_unpack_info("Repair", T("[%s] Repaired in %s") % (self.setname, elapsed))
            logging.info("Repaired %s in %s", self.setname, elapsed)
            if in_place := self.repairer.in_place_files:
                logging.debug("Repaired in place in %s: %s", self.setname, ", ".join(in_place))
        return result

    def files_used(self, joinables: list[str]) -> tuple[list[str], list[str]]:
        """The joinables par2 took blocks from, so par_cleanup can remove them, and the full paths
        of the extra files it took blocks from that are neither part of the finished set nor
        described by another set of the job. Must be called before repair().
        """
        by_name = {get_filename(path): path for path in joinables}
        kept = {os.path.normcase(entry["target"]) for entry in self.repairer.files}
        kept |= {os.path.normcase(path) for path in self.repairer.renames}
        kept |= {os.path.normcase(path) for path in joinables}
        kept |= _other_sets_files(self.nzo, self.setname)

        used_joinables = []
        used_extras = []
        for filename in self.blocks_from:
            if (path := by_name.get(get_filename(filename))) and path not in used_joinables:
                used_joinables.append(path)
            path = os.path.join(self.nzo.download_path, filename)
            if os.path.normcase(path) not in kept and path not in used_extras:
                used_extras.append(path)
        return used_joinables, used_extras

    def fail(self, result: sabctools.Par2Result):
        """Fail the job with the reason par2 gives for a non-success Par2Result, and drop this session"""
        error = self.last_error

        # Only a write par2 could not finish points at a full disk
        if error and error["code"] in (
            sabctools.Par2ErrorCode.FILE_CREATE_FAILED,
            sabctools.Par2ErrorCode.FILE_WRITE_FAILED,
        ):
            msg = T("Repairing failed, %s") % T("Disk full")
        elif result == sabctools.Par2Result.MEMORY_ERROR:
            msg = T("Repairing failed, %s") % T("Out of memory")
        elif error and error["message"]:
            msg = T("Repairing failed, %s") % error["message"]
        else:
            msg = T("Repairing failed, %s") % result.name

        self.nzo.fail_msg = msg
        self.nzo.set_unpack_info("Repair", msg, self.setname)
        self.nzo.status = Status.FAILED
        if error:
            logging.info(
                "Repair of %s failed: %s: %s%s",
                self.setname,
                result.name,
                error["message"],
                " (%s)" % error["filename"] if error["filename"] else "",
            )
        else:
            logging.info("Repair of %s failed: %s", self.setname, result.name)
        discard(self.nzo, self.setname)

    def fetch_blocks(self, needed: int) -> bool:
        """Queue par2 files holding at least needed more recovery blocks, False when the job has none left"""
        added = self.nzo.get_extra_blocks(self.setname, needed)
        if not added:
            return False
        self.nzo.set_action_line(T("Fetching"), T("Fetching %s blocks...") % str(added))
        self.nzo.status = Status.FETCHING
        return True

    @property
    def last_error(self) -> Optional["sabctools.Par2LastError"]:
        """Why the last call failed, or None where it did not."""
        return self.repairer.last_error if self.repairer else None

    def _on_error(self, code: sabctools.Par2ErrorCode, message: str, filename: str):
        """Called from par2's worker threads once per error, as it is found."""
        try:
            if filename:
                logging.info("par2 error in %s: %s: %s (%s)", self.setname, code.name, message, filename)
            else:
                logging.info("par2 error in %s: %s: %s", self.setname, code.name, message)
        except Exception:
            logging.debug("Failed to report a par2 error", exc_info=True)

    def _on_warning(self, code: sabctools.Par2WarningCode, message: str, filename: str):
        """Called from par2's worker threads once per warning, as it is found."""
        try:
            if filename:
                logging.info("par2 warning in %s: %s: %s (%s)", self.setname, code.name, message, filename)
            else:
                logging.info("par2 warning in %s: %s: %s", self.setname, code.name, message)
        except Exception:
            logging.debug("Failed to report a par2 warning", exc_info=True)

    def _on_file_done(self, filename: str, blocks_found: int, blocks_total: int):
        """One call per file par2 finishes scanning."""
        try:
            if blocks_found:
                self.blocks_from[filename] = blocks_found
        except Exception:
            logging.debug("Failed to record par2 block source", exc_info=True)

    def _on_progress(self, stage: str, filename: str, percent: int):
        """Called from par2's worker threads while par2 holds the repairer's lock"""
        try:
            if stage == "loading":
                return

            if filename:
                self.files_seen += 1
                self.last_percent = -1

            if stage == "verifying":
                if filename:
                    self.nzo.set_action_line(T("Verifying"), "%02d/%02d" % (self.files_seen, self.file_count))
            elif stage == "repairing":
                if percent > self.last_percent:
                    self.last_percent = percent
                    self.nzo.status = Status.REPAIRING
                    self.nzo.set_action_line(
                        T("Repairing"),
                        "%2d%% %s" % (percent, sabnzbd.newsunpack.add_time_left(percent, self.stage_start)),
                    )
            elif stage == "verifying_repair":
                if filename:
                    self.nzo.set_action_line(T("Verifying repair"), "%02d/%02d" % (self.files_seen, self.file_count))
        except Exception:
            logging.debug("Failed to report par2 progress", exc_info=True)


def _other_sets_files(nzo: NzbObject, setname: str) -> set[str]:
    """The files another par2 set of the job describes, as normalised full paths"""
    paths = set()
    for other, par2pack in nzo.par2packs.items():
        if other != setname and par2pack:
            for name in par2pack:
                paths.add(os.path.normcase(os.path.join(nzo.download_path, os.path.normpath(name))))
    return paths


def get_session(nzo: NzbObject, setname: str) -> Optional[RepairSession]:
    """Return the live session for this set, if there is one."""
    session = nzo.par2_sessions.get(setname)
    if session is not None and session.repairer is not None:
        return session
    if session is not None:
        discard(nzo, setname)
    return None


def create_session(nzo: NzbObject, setname: str, parfile: str) -> RepairSession:
    session = RepairSession(nzo, setname, parfile)
    nzo.par2_sessions[setname] = session
    return session


def discard(nzo: NzbObject, setname: Optional[str] = None):
    """Drop sessions for a job, or for one of its sets."""
    for name in [setname] if setname else list(nzo.par2_sessions):
        if session := nzo.par2_sessions.pop(name, None):
            session.close()


def cancel(nzo: NzbObject):
    """Ask any in-flight verify or repair for this job to stop."""
    for setname, session in list(nzo.par2_sessions.items()):
        if repairer := session.repairer:
            logging.info("Cancelling par2 repair of %s", setname)
            repairer.cancel()


def article_backed_blocks(nzo: NzbObject, repairer: sabctools.Par2Repairer) -> dict[str, list[Optional[bool]]]:
    """What the articles say of each par2 block of the direct-written files: present, missing or unknown"""
    if not cfg.par2_quick_verify():
        return {}

    blocksize = repairer.block_size
    if not blocksize:
        return {}

    known = {}
    for entry, nzf in _downloaded_files(nzo, repairer.files):
        if entry["target"] in nzo.par2_rewritten:
            continue
        checksums = repairer.block_checksums(entry["name"])
        if blocks := _blocks_from_articles(nzf, blocksize, entry["blocks"], entry["target"], entry["size"], checksums):
            known[entry["name"]] = blocks
    return known


def article_damaged_ranges(nzo: NzbObject, repairer: sabctools.Par2Repairer) -> dict[str, list[tuple[int, int]]]:
    """The (offset, length) of the bytes of each direct-written file that no intact article covers"""
    if not cfg.par2_quick_verify():
        return {}

    damaged = {}
    for entry, nzf in _downloaded_files(nzo, repairer.files):
        if entry["target"] in nzo.par2_rewritten:
            continue
        if ranges := _damaged_ranges(nzf, entry["target"], entry["size"]):
            damaged[entry["name"]] = ranges
    return damaged


def _damaged_ranges(nzf, target: str, size: int) -> Optional[list[tuple[int, int]]]:
    """Every byte of one file not covered by an article that passed its yEnc check, was
    written where it belongs and overlaps no other article. par2 takes these on trust, so
    they may say more is damaged than is but never less"""
    if not nzf.direct_written:
        return None

    try:
        if os.path.getsize(target) != size:
            return None
    except OSError:
        return None

    # Every article which may have written to the file, failed ones included
    spans = sorted(
        (
            article.data_begin,
            article.data_begin + max(article.data_size or 0, article.decoded_size or 0),
            _intact(article),
        )
        for article in nzf.decodetable
        if article.data_begin is not None and (article.data_size or article.decoded_size)
    )

    # Articles whose yEnc headers place them over each other cannot all be where they say
    covered = []
    furthest = 0
    for index, (start, end, intact) in enumerate(spans):
        alone = start >= furthest and (index + 1 == len(spans) or spans[index + 1][0] >= end)
        furthest = max(furthest, end)
        if intact and alone and start < size:
            covered.append((start, min(end, size)))

    ranges = []
    position = 0
    for start, end in covered:
        if start > position:
            ranges.append((position, start - position))
        position = end
    if position < size:
        ranges.append((position, size - position))

    # Nothing intact to read, or nothing to repair
    if not covered or not ranges:
        return None

    try:
        with open(target, "rb+") as handle:
            os.fsync(handle.fileno())
    except OSError:
        logging.info("Could not flush %s to disk, so par2 rebuilds its damaged blocks whole", target, exc_info=True)
        return None

    return ranges


def _intact(article) -> bool:
    """The article passed its yEnc check, decoded to its full size and was written where it belongs"""
    return (
        article.crc32 is not None
        and article.on_disk
        and article.data_begin is not None
        and bool(article.data_size)
        and article.decoded_size == article.data_size
    )


def _downloaded_files(nzo: NzbObject, entries: list[dict]) -> Iterator[tuple[dict, NzbFile]]:
    """Each par2 file entry with the finished file of the job it names"""
    # A file in a subdirectory may be named with either separator
    by_name = {os.path.normpath(nzf.filename): nzf for nzf in nzo.finished_files}
    for entry in entries:
        if nzf := by_name.get(os.path.normpath(correct_unknown_encoding(entry["name"]))):
            yield entry, nzf


def _blocks_from_articles(
    nzf, blocksize: int, blockcount: int, target: str, size: int, checksums: Optional[list[int]]
) -> Optional[list[Optional[bool]]]:
    """Mark each block of one file present where the articles covering it prove it holds what
    par2 records for it, missing where it overlaps data known to be lost, and unknown otherwise"""
    if not nzf.direct_written or not checksums or len(checksums) != blockcount:
        return None

    try:
        filesize = os.path.getsize(target)
    except OSError:
        return None

    # failed is set when an article failed its yEnc check or never arrived. One reloaded
    # on a retry is on disk with no crc32 and says nothing about its blocks
    good = []
    lost = []
    previous_end = 0
    since_good = []
    for article in nzf.decodetable:
        placed = article.data_begin is not None and article.data_size
        if _intact(article):
            if since_good and all(other.failed for other in since_good):
                lost.append((previous_end, article.data_begin))
            since_good = []
            previous_end = article.data_begin + article.data_size
            good.append(article)
            continue
        if article.failed and placed:
            lost.append((article.data_begin, article.data_begin + article.data_size))
        since_good.append(article)
    if since_good and all(other.failed for other in since_good):
        lost.append((previous_end, filesize))
    if not good and not lost:
        return None

    # Every article arrived intact, they lie end to end over the whole file, and together
    # they hold what par2 records for it
    whole_file = False
    if filesize == size and nzf.crc32 is not None and len(good) == len(nzf.decodetable):
        par2_crc = 0
        full, tail = divmod(size, blocksize)
        for checksum in checksums[:full]:
            par2_crc = sabctools.crc32_combine(par2_crc, checksum, blocksize)
        if tail:
            par2_crc = sabctools.crc32_combine(
                par2_crc, sabctools.crc32_zero_unpad(checksums[full], blocksize - tail), tail
            )

        # Articles lie end to end in decodetable order, the order nzf.crc32 is combined in
        position = 0
        for article in good:
            if article.data_begin != position or article.decoded_size != article.data_size:
                break
            position += article.data_size
        else:
            whole_file = nzf.crc32 == par2_crc and position == size

    if whole_file:
        blocks = [True] * blockcount
    else:
        pieces = _pieces_by_block(good, blocksize)
        blocks = []
        for block in range(blockcount):
            start = block * blocksize
            # par2 pads the final block
            end = min(start + blocksize, filesize)
            if start >= filesize:
                blocks.append(False)
            elif any(lost_start < end and lost_end > start for lost_start, lost_end in lost):
                blocks.append(False)
            elif _block_matches(pieces.get(block, []), start, end, blocksize, checksums[block]):
                blocks.append(True)
            else:
                blocks.append(None)

    # Nothing is taken on trust that is not yet on the disk
    if any(blocks):
        try:
            with open(target, "rb+") as handle:
                os.fsync(handle.fileno())
        except OSError:
            logging.info("Could not flush %s to disk, so par2 checks it in full", target, exc_info=True)
            return None

    return blocks


def _pieces_by_block(good: list, blocksize: int) -> dict[int, list[tuple[int, int, int]]]:
    """The (start, length, crc32) of each piece of the good articles, by the block it lies in"""
    pieces: dict[int, list[tuple[int, int, int]]] = {}
    for article in good:
        if article.block_size != blocksize or article.block_crcs is None or article.decoded_size != article.data_size:
            continue
        position = article.data_begin
        end = article.data_begin + article.data_size
        article_pieces = []
        for crc in article.block_crcs:
            piece_end = min((position // blocksize + 1) * blocksize, end)
            article_pieces.append((position // blocksize, (position, piece_end - position, crc)))
            position = piece_end
        # Pieces that do not add up to the article are not used
        if position == end:
            for block, piece in article_pieces:
                pieces.setdefault(block, []).append(piece)
    return pieces


def _block_matches(pieces: list[tuple[int, int, int]], start: int, end: int, blocksize: int, checksum: int) -> bool:
    """The pieces lie end to end over the block and together hold the CRC32 par2 records for it"""
    crc = 0
    position = start
    for piece_start, length, piece_crc in sorted(pieces):
        if piece_start != position:
            return False
        crc = sabctools.crc32_combine(crc, piece_crc, length)
        position += length
    if position != end:
        return False
    if end - start < blocksize:
        checksum = sabctools.crc32_zero_unpad(checksum, blocksize - (end - start))
    return crc == checksum


def parfile_paths(nzo: NzbObject) -> list[str]:
    """Every par2 file for this job on disk that is not still being downloaded"""
    pending = {nzf.filename for nzf in nzo.files}
    for extrapars in nzo.extrapars.values():
        # A file a retry found complete on disk is assembled without its articles loaded
        pending.update(nzf.filename for nzf in extrapars if not (nzf.completed or nzf.assembled))
    return [
        path
        for path in globber_full(nzo.download_path)
        if get_ext(path) == ".par2" and get_filename(path) not in pending
    ]
