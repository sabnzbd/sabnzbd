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
sabnzbd.par2file - All par2-related functionality
"""

import hashlib
import logging
import os
import re
import struct
import sabctools
from array import array
from dataclasses import dataclass, field, fields
from typing import BinaryIO, Optional

from sabnzbd.constants import MEBI
from sabnzbd.encoding import correct_unknown_encoding, unicode_nfc_normalize
from sabnzbd.filesystem import get_basename, get_filename
from sabnzbd.misc import int_conv
from sabnzbd.nzb.article import Article

PROBABLY_PAR2_RE = re.compile(r"(.*)\.vol(\d*)[+\-](\d*)\.par2", re.I)
SCAN_LIMIT = 10 * MEBI
PACKET_SEARCH_CHUNK = 2**16
PAR_PKT_ID = b"PAR2\x00PKT"
PAR_MAIN_ID = b"PAR 2.0\x00Main\x00\x00\x00\x00"
PAR_FILE_ID = b"PAR 2.0\x00FileDesc"
PAR_UNICODE_FILE_ID = b"PAR 2.0\x00UniFileN"
PAR_CREATOR_ID = b"PAR 2.0\x00Creator\x00"
PAR_SLICE_ID = b"PAR 2.0\x00IFSC\x00\x00\x00\x00"
PAR_RECOVERY_ID = b"RecvSlic"
PAR_RECOVERY_SLICE_ID = b"PAR 2.0\x00" + PAR_RECOVERY_ID


@dataclass(slots=True)
class FilePar2Info:
    """Class for keeping track of par2 information of a file"""

    filename: str
    hash16k: bytes
    filesize: int
    filehash: Optional[int] = None
    has_duplicate: bool = False
    blocksize: int = 0
    blockcount: int = 0
    # The CRC32 of each block
    blockcrcs: array = field(default_factory=lambda: array("I"), compare=False, repr=False)

    def __getstate__(self):
        return None, {item.name: getattr(self, item.name) for item in fields(self) if item.name != "blockcrcs"}

    def __setstate__(self, state):
        # Jobs queued before the block geometry was recorded unpickle without it
        self.blocksize = 0
        self.blockcount = 0
        self.blockcrcs = array("I")
        for name, value in state[1].items():
            setattr(self, name, value)


def uncovered_blocks(ranges: list[tuple[int, int]], blocksize: int, blockcount: int, filesize: int) -> int:
    """How many blocks of a file none of the byte ranges covers in full"""
    merged: list[list[int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])

    uncovered = 0
    index = 0
    for block in range(blockcount):
        start = block * blocksize
        end = min(start + blocksize, filesize)
        if start >= filesize:
            uncovered += 1
            continue
        while index < len(merged) and merged[index][1] <= start:
            index += 1
        if not (index < len(merged) and merged[index][0] <= start and merged[index][1] >= end):
            uncovered += 1
    return uncovered


def pieces_by_block(articles: list[Article], blocksize: int) -> dict[int, list[tuple[int, int, int]]]:
    """The (start, length, crc32) of each piece of the intact articles, by the block it lies in"""
    pieces: dict[int, list[tuple[int, int, int]]] = {}
    for article in articles:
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


def covered_crc(pieces: list[tuple[int, int, int]], start: int, end: int) -> Optional[int]:
    """The CRC32 of the pieces when they lie end to end from start to end"""
    crc = 0
    position = start
    for piece_start, length, piece_crc in sorted(pieces):
        if piece_start != position:
            return None
        crc = sabctools.crc32_combine(crc, piece_crc, length)
        position += length
    return crc if position == end else None


def par2_block_matches(
    articles: list[Article],
    last_end: Optional[int],
    candidates: list[FilePar2Info],
    begin: int = 0,
    end: Optional[int] = None,
) -> tuple[dict[int, int], set[int]]:
    """The number of par2 blocks covered by the intact articles that match each candidate and no other,
    by the index of the candidate, and the candidates a covered block differs from. Only blocks that
    overlap begin to end are checked. Blocks of zeros never match. last_end is where the last article
    of the file ends, when it arrived intact, and contradicts a candidate of another size."""
    unique: dict[int, int] = {}
    contradicted = set()
    by_size: dict[int, list[int]] = {}
    for index, candidate in enumerate(candidates):
        by_size.setdefault(candidate.blocksize, []).append(index)
        if last_end is not None and last_end != candidate.filesize:
            contradicted.add(index)

    for blocksize, indexes in by_size.items():
        # The CRC32 of a block of zeros
        zeros = sabctools.crc32_multiply(0xFFFFFFFF, sabctools.crc32_xpow8n(blocksize)) ^ 0xFFFFFFFF
        matches: dict[int, list[int]] = {}
        blocks = pieces_by_block(articles, blocksize)
        # Articles not split at this block size count whole when they lie inside one block
        for article in articles:
            if (article.block_size != blocksize or article.block_crcs is None) and (
                article.decoded_size == article.data_size
            ):
                block = article.data_begin // blocksize
                if (article.data_begin + article.data_size - 1) // blocksize == block:
                    blocks.setdefault(block, []).append((article.data_begin, article.data_size, article.crc32))
        for block, pieces in blocks.items():
            start = block * blocksize
            if start + blocksize <= begin or (end is not None and start >= end):
                continue
            full_crc = covered_crc(pieces, start, start + blocksize)
            for index in indexes:
                candidate = candidates[index]
                length = blocksize
                crc = full_crc
                if block >= candidate.blockcount:
                    if crc is not None:
                        contradicted.add(index)
                    continue
                if block == candidate.blockcount - 1 and (tail := candidate.filesize - start) < blocksize:
                    # par2 pads the last block
                    if last_end != candidate.filesize:
                        continue
                    length = tail
                    crc = covered_crc(pieces, start, candidate.filesize)
                if crc is None:
                    continue
                if crc != sabctools.crc32_zero_unpad(candidate.blockcrcs[block], blocksize - length):
                    contradicted.add(index)
                elif crc != sabctools.crc32_zero_unpad(zeros, blocksize - length):
                    matches.setdefault(block, []).append(index)
        for holders in matches.values():
            if len(holders) == 1:
                unique[holders[0]] = unique.get(holders[0], 0) + 1
    return unique, contradicted


def match_par2_blocks(
    articles: list[Article], last_end: Optional[int], candidates: list[FilePar2Info]
) -> Optional[FilePar2Info]:
    """The candidate a file is, from the par2 blocks its intact articles cover: at least two blocks
    that match it and no other candidate, none that match another candidate alone, and none that
    differ from it"""
    unique, contradicted = par2_block_matches(articles, last_end, candidates)
    if len(unique) == 1:
        index, count = unique.popitem()
        if count >= 2 and index not in contradicted:
            return candidates[index]
    return None


def has_par2_in_filename(filename: str) -> bool:
    """Check quickly whether filename has '.par2' in it"""
    if ".par2" in filename.lower():
        return True
    return False


def is_par2_file(filepath: str) -> bool:
    """Check whether file has par2 signature"""
    if os.path.exists(filepath):
        try:
            with open(filepath, "rb") as f:
                buf = f.read(8)
                return buf.startswith(PAR_PKT_ID)
        except Exception:
            pass
    return False


def analyse_par2(name: str, filepath: Optional[str] = None, size: int = 0, blocksize: int = 0) -> tuple[str, int, int]:
    """Parse the name of a par2-file into its set, volume number and number of recovery blocks
    Without a block count in the name, the blocks are counted in filepath or else
    estimated from the size and blocksize of a single-number volume (e.g. ".vol-01.par2")
    return setname, vol, block
    """
    name = name.strip()
    m = PROBABLY_PAR2_RE.search(name)
    if m and m.group(2):
        return m.group(1), int_conv(m.group(2)), int_conv(m.group(3))

    block = 0
    if m:
        # Single-number volume, the number is an index and not a block count
        setname = m.group(1)
        vol = int_conv(m.group(3))
    else:
        # Base-par2 file
        setname = get_basename(name).strip()
        vol = 0

    # No block count in the name, need deep inspection
    # We already know it's a par2 from the is_parfile
    if filepath:
        try:
            with open(filepath, "rb") as f:
                tail = b""
                while buf := f.read(PACKET_SEARCH_CHUNK):
                    buf = tail + buf
                    block += buf.count(PAR_RECOVERY_SLICE_ID)
                    # A marker can span two reads
                    tail = buf[1 - len(PAR_RECOVERY_SLICE_ID) :]
        except Exception:
            pass
    if m and not block and size and blocksize:
        # Each recovery block is the blocksize plus a 68 byte packet header
        block = size // (blocksize + 68)
    return setname, vol, block


def find_packet(f: BinaryIO) -> bool:
    """Move to the start of the next packet header, False when the file has none left"""
    carried = f.read(len(PAR_PKT_ID))
    if carried == PAR_PKT_ID:
        f.seek(-len(PAR_PKT_ID), os.SEEK_CUR)
        return True
    while chunk := f.read(PACKET_SEARCH_CHUNK):
        buf = carried + chunk
        if (found := buf.find(PAR_PKT_ID)) >= 0:
            f.seek(found - len(buf), os.SEEK_CUR)
            return True
        # A header split across two reads starts in the last bytes of the first
        carried = buf[-(len(PAR_PKT_ID) - 1) :]
    return False


def parse_par2_file(fname: str, md5of16k: dict[bytes, str]) -> tuple[str, dict[str, FilePar2Info]]:
    """Get the hash table and the first-16k hash table from a PAR2 file
    Return as dictionary, indexed on names or hashes for the first-16 table
    The input md5of16k is modified in place and thus not returned!

    Note that par2 can and will appear in random order, so the code has to collect data first
    before we process them!

    For a full description of the par2 specification, visit:
    http://parchive.sourceforge.net/docs/specifications/parity-volume-spec/article-spec.html
    """
    set_id = slice_size = coeff = nr_files = None
    filepar2info = {}
    filecrc32 = {}
    unicodenames = {}
    seen_packets = set()
    table = {}
    duplicates16k = []

    try:
        total_size = os.path.getsize(fname)
        with open(fname, "rb") as f:
            while find_packet(f):
                packet_start = f.tell()
                f.seek(len(PAR_PKT_ID), os.SEEK_CUR)

                # All packages start with a header before the body
                # 8	  : PAR2\x00PKT
                # 8	  : Length of the entire packet. Must be multiple of 4. (NB: Includes length of header.)
                # 16  : MD5 Hash of packet.
                # 16  : Recovery Set ID.
                # 16  : Type of packet.
                # ?*4 : Body of Packet. Must be a multiple of 4 bytes.

                # Length must be multiple of 4, at least 64 and fit in the file
                length = f.read(8)
                if len(length) < 8:
                    break
                pack_len = struct.unpack("<Q", length)[0]
                if pack_len % 4 or not 64 <= pack_len <= total_size - f.tell() + 16:
                    # The next packet may start anywhere after this header
                    f.seek(packet_start + len(PAR_PKT_ID))
                    continue

                # Next 16 bytes is md5sum of this packet
                md5sum = f.read(16)

                # Recovery packets are skipped over unread
                set_and_type = f.read(32)
                if set_and_type[16:32] == PAR_RECOVERY_SLICE_ID:
                    f.seek(pack_len - 64, os.SEEK_CUR)
                    continue

                # Read and check the data
                # Subtract 64 because we already read these bytes of the header
                data = set_and_type + f.read(pack_len - 64)
                if md5sum != hashlib.md5(data).digest():
                    f.seek(packet_start + len(PAR_PKT_ID))
                    continue

                # Only the recovery set of the first packet is read, as par2 does
                if set_id is None:
                    set_id = data[:16].hex()
                elif data[:16].hex() != set_id:
                    continue

                # On large files, we stop once we have all the listings and crc32 data and a packet comes
                # round again, which ends the first copy of the critical packets
                # Our unit-tests do not include large par2 files, so we cannot verify cases like #3164!
                # On smaller files, we scan them fully to get the par2-creator
                if md5sum in seen_packets:
                    if total_size > SCAN_LIMIT and len(filepar2info) == nr_files == len(filecrc32):
                        break
                    continue
                seen_packets.add(md5sum)

                # See if it's any of the packages we care about
                par2_packet_type = data[16:32]

                if par2_packet_type == PAR_FILE_ID:
                    # The FileDesc packet looks like:
                    # 16 : "PAR 2.0\0FileDesc"
                    # 16 : FileId
                    # 16 : Hash for full file
                    # 16 : Hash for first 16K
                    #  8 : File length
                    # xx : Name (multiple of 4, padded with \0 if needed)

                    fileid = data[32:48].hex()
                    if filepar2info.get(fileid):
                        # Already have data
                        continue
                    hash16k = data[64:80]
                    filesize = struct.unpack("<Q", data[80:88])[0]
                    filename = correct_unknown_encoding(data[88:].strip(b"\0"))
                    filepar2info[fileid] = FilePar2Info(filename, hash16k, filesize)
                elif par2_packet_type == PAR_UNICODE_FILE_ID:
                    # The Unicode Filename packet looks like:
                    # 16 : "PAR 2.0\0UniFileN"
                    # 16 : FileId
                    # xx : Name in UTF-16LE (multiple of 4, padded with \0 if needed)
                    fileid = data[32:48].hex()
                    if fileid in unicodenames:
                        continue
                    try:
                        unicodenames[fileid] = unicode_nfc_normalize(data[48:].decode("utf-16-le").rstrip("\0"))
                    except UnicodeDecodeError:
                        logging.debug("Discarding Unicode Filename packet that does not hold UTF-16")
                elif par2_packet_type == PAR_CREATOR_ID:
                    # From here until the end is the creator-text
                    # Useful in case of bugs in the par2-creating software
                    # "PAR 2.0\x00Creator\x00"
                    par2creator = data[32:].strip(b"\0")  # Remove any trailing \0
                    logging.debug(
                        "Par2-creator of %s is: %s", get_filename(f.name), correct_unknown_encoding(par2creator)
                    )
                elif par2_packet_type == PAR_MAIN_ID:
                    # The Main packet looks like:
                    # 16 : "PAR 2.0\0Main"
                    # 8  : Slice size
                    # 4  : Number of files in the recovery set
                    slice_size = struct.unpack("<Q", data[32:40])[0]
                    coeff = sabctools.crc32_xpow8n(slice_size)
                    nr_files = struct.unpack("<I", data[40:44])[0]
                elif par2_packet_type == PAR_SLICE_ID:
                    # "PAR 2.0\0IFSC\0\0\0\0"
                    fileid = data[32:48].hex()
                    if not filecrc32.get(fileid):
                        # Per block: 16 bytes of MD5, then the CRC32
                        filecrc32[fileid] = [crc for _, crc in struct.iter_unpack("<16sI", memoryview(data)[48:])]

            # Process all the data
            for fileid in filepar2info.keys():
                par2info = filepar2info[fileid]
                # The name in the Unicode Filename packet takes precedence
                if unicodename := unicodenames.get(fileid):
                    par2info.filename = unicodename

                # Sanity check
                if not filecrc32.get(fileid) or not nr_files or not slice_size:
                    logging.debug("Missing essential information for %s", par2info)
                    continue

                # Handle also cases where slice_size is exact match for filesize
                # We currently don't have an unittest for that!
                slices = par2info.filesize // slice_size
                slice_nr = 0
                crc32 = 0
                while slice_nr < slices:
                    crc32 = sabctools.crc32_multiply(crc32, coeff) ^ filecrc32[fileid][slice_nr]
                    slice_nr += 1

                if tail_size := par2info.filesize % slice_size:
                    crc32 = sabctools.crc32_combine(
                        crc32, sabctools.crc32_zero_unpad(filecrc32[fileid][-1], slice_size - tail_size), tail_size
                    )
                par2info.filehash = crc32
                # Block geometry only where the checksums cover the file exactly
                if len(filecrc32[fileid]) == -(-par2info.filesize // slice_size):
                    par2info.blocksize = slice_size
                    par2info.blockcount = len(filecrc32[fileid])
                    par2info.blockcrcs = array("I", filecrc32[fileid])

                # We found hash data, add it to final table
                table[par2info.filename] = par2info

                # Check for md5of16k duplicates
                if par2info.hash16k not in md5of16k:
                    md5of16k[par2info.hash16k] = par2info.filename
                elif md5of16k[par2info.hash16k] != par2info.filename:
                    # Not unique and not already linked to this file
                    # Mark and remove to avoid false-renames
                    duplicates16k.append(par2info.hash16k)
                    table[par2info.filename].has_duplicate = True

    except Exception:
        logging.info("Par2 parser crashed in file %s", fname)
        logging.debug("Traceback: ", exc_info=True)
        table = {}
        set_id = None

    # Have to remove duplicates at the end to make sure
    # no trace is left in case of multi-duplicates
    for hash16k in duplicates16k:
        if hash16k in md5of16k:
            old_name = md5of16k.pop(hash16k)
            logging.debug("Par2-16k signature of %s not unique, discarding", old_name)

    # Sort table by filename
    # This is necessary because of the rare case that a set contains duplicate files.
    # The crc32 quick check loops over files in the set and considered if they match an NzbFile.
    # For example in a set with the packets in the order 003, 004, 001, 002 with 002 and 003 being identical files:
    # We would start with 003 and the first match would be 002, therefore rename 002 to 003 overwriting the also
    # downloaded 003 file.
    # Finally, we would process 002 and the first unverified path will be 003 so rename 003 back to 002.
    # The end result is we would have moved a single file from 002 to 003 to 002 and end up missing 003.
    table = {filename: table[filename] for filename in sorted(table.keys())}

    return set_id, table
