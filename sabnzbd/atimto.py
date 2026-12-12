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

"""sabnzbd.atimto - The Atimto (UseNeXT / Tangysoft) binary RPC protocol.

Reverse engineered from Tangysoft v0.3.6425.13889 (code$AppNameLink.exe).
Atimto is UseNeXT's internal Usenet search index; the Tangysoft client talks
to it over a custom binary RPC protocol on plain TCP (port 443):

  * Client -> Server: blocks of  ``0xFF 0x01`` + payload XOR keystream.
    The keystream is an evolving 20-byte table: for each plaintext byte ``p``
    at position ``i`` the wire byte is ``p ^ T[i % 20]``, and afterwards
    ``T[i % 20] = (T[i % 20] + p) & 0xFF``. The table persists for the whole
    connection, across flushes.
  * The hello (``Int32(5) Int32(255) Word(3) Int32(0) Int32(0) Int32(0)
    Int32(1)``) is buffered and flushed together with the first method call -
    one wire block, as the Tangysoft capture shows. 5 = protocol version
    (the server accepts 3, 4 and 5), 255 = encoding feature flag and
    ``Word(n)`` is followed by exactly n Int32 zeros.
  * Method-call envelope: ``StringA(method) Int32(91) String(AppVers)
    String(UTF-16BE, OS name) Bool(compression) Int32(1) Int32(0)`` followed
    by the method arguments. Int32(91) is a version/encoding hint (<=16 ->
    UTF-16 answers; 17..89 -> ASCII; >=90 -> gzip). AppVers is the client
    protocol version: "5.65" or "6.0.1.0" pass the server's gate, an empty
    string or "0.3.6425.13889" gets ``"4- Client is too old."`` - which is
    why Tangysoft 0.3 itself and a naive client both fail here.
  * Server -> Client: one gzip stream wraps the whole answer (until
    zlib.eof; the server answers one call per connection and may hang up
    right after). First byte = Bool ok (CheckError): 0 -> GetString() with
    the error text, 1 -> typed return values. GetString() interns strings:
    tag 0 = ``[Int32 byte length][UTF-8]`` -> idToString[n++], tag 1 =
    ``[Int32 id]`` -> back-reference. Errors come uncompressed.
  * Values are big endian: Word = 2 bytes, Int = 4 bytes, Long = 8 bytes,
    Bool = 1 byte, String = ``[Int32 char length][UTF-16BE]``,
    StringA = ``[Int32 length][ASCII]``, Date = 8-byte .NET ticks,
    ByteArray = ``[Int32 length][raw bytes]``.

Search arguments after the envelope (category is StringA/ASCII, "" = all
groups; between moreResults and isGeneratedQuery there must be
String(language), e.g. "en-US")::

    search / search_threads : String(query) StringA(cat) Bool(more) String(lang) Bool(isGen)
    search_s                : String(query) Int32(sysCatID) Bool(more) String(lang) Bool(isGen)
    search_virtual          : String(query) [Bool(1) StringA(group)]* Bool(0) Bool(more) String(lang) Bool(isGen)
    thread_files            : Int64(threadID)
    msgid / msgid_batch     : Int64(fileID) / Int32(count) + count*Int64(fileID)
    get_nfo / get_comments  : Int64(threadID)
    similar_filegroups      : Int64(filegroupID) Int32(maxCount) Int32(minScore)

Limits: max. 200 files / 400 filegroups per query.
"""

from __future__ import annotations

import html as html_lib
import logging
import re
import socket
import struct
import urllib.parse
import zlib
from datetime import datetime, timedelta, timezone

import requests

import sabnzbd
from sabnzbd.misc import get_base_url, to_units
from sabnzbd.nzbsearch import DEFAULT_TIMEOUT, SEARCH_LIMIT, IndexerError, SearchResult, UNKNOWN_AGE

DEFAULT_HOST = "search.usenext.de"
"""Atimto RPC endpoint (server key "searchserver" in Tangysoft's UrlMapping)."""

DEFAULT_PORT = 443

DEFAULT_APP_VERS = "5.65"
"""Client protocol version that passes the server's gate ("" gets err_4)."""

ATIMTO_TIMEOUT = 45
"""Socket timeout for the RPC client. The Tangysoft server can take 30+ s to
answer a query (measured: empty discover search ~30 s), so the Newznab HTTP
DEFAULT_TIMEOUT is too short here."""

MAX_RESULTS = 400
"""Server-side cap of filegroups per query; more needs a narrower search."""

NZB_PARTS_CHUNK = 100
"""msgid_batch chunk size when building an NZB (concept B3)."""

RESULT_ID = 0x0100
"""Response id marking a successful result (legacy single-string framing)."""

MAX_RESPONSE_SIZE = 64 * 1024 * 1024
"""Sanity bound for decompressed responses; a huge value means a foreign protocol."""

INITTABLE = bytes(
    [
        0xA8,
        0xD7,
        0x5C,
        0xEC,
        0xCE,
        0x80,
        0x54,
        0x52,
        0x65,
        0xD8,
        0x20,
        0x9B,
        0xE2,
        0x04,
        0x2F,
        0x2A,
        0x5E,
        0x51,
        0xF4,
        0x4E,
    ]
)
"""Initial keystream table, captured from the Tangysoft client."""

BINSEARCH_URL = "https://binsearch.info"
"""Fallback search provider - Tangysoft SearchServer.List id 2."""

BINSEARCH_SEARCH_URL = BINSEARCH_URL + "/?q={query}&max={max_results}"
"""Tangysoft's own external search link (age filter dropped: it changed no row in 2026)."""

DOTNET_EPOCH = datetime(1, 1, 1, tzinfo=timezone.utc)


def dotnet_ticks_to_datetime(ticks: int) -> datetime:
    """Convert .NET DateTime ticks (including the Kind bits) into a UTC datetime.

    ``DateTime.MinValue`` (ticks == 0) means "no date": 0001-01-01 would make
    ``timestamp()`` raise on Windows, so it maps to UNKNOWN_AGE instead.
    """
    if not ticks:
        return UNKNOWN_AGE
    return DOTNET_EPOCH + timedelta(microseconds=(ticks & 0x3FFFFFFFFFFFFFFF) // 10)


class Keystream:
    """The evolving-table XOR used by RpcWriteStream/RpcReadStream."""

    def __init__(self, table: bytes = INITTABLE) -> None:
        self._table = bytearray(table)

    def scramble(self, plain: bytes) -> bytes:
        """Plaintext bytes -> ``0xFF 0x01`` + xored payload (table evolves)."""
        out = bytearray((0xFF, 0x01))
        table = self._table
        for index, value in enumerate(plain):
            slot = index % 20
            out.append(value ^ table[slot])
            table[slot] = (table[slot] + value) & 0xFF
        return bytes(out)

    def descramble(self, wire: bytes) -> bytes:
        """``0xFF 0x01`` + payload -> plaintext (table evolves)."""
        out = bytearray()
        table = self._table
        for index, value in enumerate(wire[2:]):
            slot = index % 20
            plain = value ^ table[slot]
            out.append(plain)
            table[slot] = (table[slot] + plain) & 0xFF
        return bytes(out)


class AtimtoError(Exception):
    """A server-side error response, e.g. ``"4- Client is too old."``."""

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        if code is None and message[:2].rstrip("-").isdigit():
            code = int(message.split("-", 1)[0])
        self.code = code


class AtimtoStream:
    """RpcStream equivalent: typed writers, flush, and response reading."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._keystream = Keystream()
        self._out = bytearray()

    # ------------------------------------------------------------------ #
    #  Writers (buffered until flush)
    # ------------------------------------------------------------------ #
    def int32(self, value: int) -> None:
        self._out += struct.pack(">i", value)

    def word(self, value: int) -> None:
        self._out += struct.pack(">H", value)

    def long64(self, value: int) -> None:
        self._out += struct.pack(">q", value)

    def boolean(self, value: bool) -> None:
        self._out += bytes((1 if value else 0,))

    def string(self, value: str) -> None:
        encoded = value.encode("utf-16-be")
        # The length field counts UTF-16 code units, not codepoints: an
        # emoji is two units.
        self._out += struct.pack(">i", len(encoded) // 2) + encoded

    def string_a(self, value: str) -> None:
        encoded = value.encode("ascii")
        self._out += struct.pack(">i", len(encoded)) + encoded

    def args(self, data: bytes) -> None:
        """Append already-encoded method arguments to the current block."""
        self._out += data

    def hello(self) -> None:
        """Buffer the 26-byte hello; it is flushed with the first call's block."""
        self.int32(5)  # protocol version; the server knows 3, 4 and 5
        self.int32(255)  # encoding feature flag
        self.word(3)  # followed by exactly 3 Int32 zeros
        self.int32(0)
        self.int32(0)
        self.int32(0)
        self.int32(1)

    def call(
        self, method: str, os_name: str = "Windows", version: int = 91, app_vers: str = "", compression: bool = True
    ) -> None:
        """Buffer the method-call envelope (arguments come after, via args()).

        The AppVers string is what makes the 2026 server answer: an empty
        AppVers (or "0.3.6425.13889") gets "4- Client is too old." for every
        call but the handshake and get_publickey.
        """
        self.string_a(method)
        self.int32(version)
        self.string(app_vers)
        self.string(os_name)
        self.boolean(compression)
        self.int32(1)
        self.int32(0)

    # ------------------------------------------------------------------ #
    #  Transport
    # ------------------------------------------------------------------ #
    def flush(self) -> None:
        self._sock.sendall(self._keystream.scramble(bytes(self._out)))
        self._out.clear()

    def _read_exactly(self, count: int) -> bytes:
        chunks = []
        got = 0
        while got < count:
            chunk = self._sock.recv(min(65536, count - got))
            if not chunk:
                raise ConnectionError(f"Atimto server closed the connection after {got}/{count} bytes")
            chunks.append(chunk)
            got += len(chunk)
        return b"".join(chunks)

    def read_raw_response(self) -> bytes:
        """Read the complete server answer (gzip transparent) as plaintext.

        The gzip stream wraps the whole response; without gzip a short
        answer is read (e.g. err_N frames or single interned strings). The
        decompressed output is capped at ``MAX_RESPONSE_SIZE``.
        """
        head = self._read_exactly(2)
        if head == b"\x1f\x8b":
            return self._read_gzip_response()
        if head[0] in (0, 1) and head[1] == 0:
            # [Bool ok][Byte str tag][Int32 length][body]: error text or a
            # single interned string (get_publickey, test)
            length_bytes = self._read_exactly(4)
            length = struct.unpack(">i", length_bytes)[0]
            if not 0 <= length <= MAX_RESPONSE_SIZE:
                raise AtimtoError(f"Implausible Atimto response length {length}")
            body = self._read_exactly(length) if length > 0 else b""
            return head + length_bytes + body
        # Unexpected shape: read whatever arrives, with a short timeout
        chunks = [head]
        total = len(head)
        previous_timeout = self._sock.gettimeout()
        self._sock.settimeout(2.0)
        try:
            while True:
                chunk = self._sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > MAX_RESPONSE_SIZE:
                    raise AtimtoError(f"Overlong Atimto response (> {MAX_RESPONSE_SIZE} bytes)")
        except TimeoutError:
            pass
        finally:
            self._sock.settimeout(previous_timeout)
        return b"".join(chunks)

    def _read_gzip_response(self) -> bytes:
        decompressor = zlib.decompressobj(zlib.MAX_WBITS | 16)
        plain = bytearray()
        pending = b"\x1f\x8b"
        while not decompressor.eof:
            if len(plain) > MAX_RESPONSE_SIZE:
                raise AtimtoError("Atimto response exceeds the size cap")
            try:
                plain += decompressor.decompress(pending, MAX_RESPONSE_SIZE + 1)
            except zlib.error as error:
                raise AtimtoError(f"Malformed Atimto response: {error}") from error
            if decompressor.unconsumed_tail:
                pending = decompressor.unconsumed_tail
            else:
                chunk = self._sock.recv(65536)
                if not chunk:
                    break
                pending = chunk
        if not decompressor.eof:
            try:
                plain += decompressor.flush()
            except zlib.error as error:
                raise AtimtoError(f"Truncated Atimto response: {error}") from error
        return bytes(plain)

    def read_response(self) -> tuple[int, bytes]:
        """Legacy ``[Word id][Int32 length][payload]`` framing.

        Only single-string calls (get_publickey, test) answer in that shape;
        structured calls use read_raw_response() + RpcReader instead.
        """
        plain = self.read_raw_response()
        if len(plain) < 6:
            raise ConnectionError(f"Atimto response too short: {plain[:40]!r}")
        response_id = struct.unpack(">H", plain[:2])[0]
        length = struct.unpack(">i", plain[2:6])[0]
        if length < 0 or len(plain) != 6 + length:
            raise AtimtoError(f"Truncated or overlong Atimto response ({len(plain)} bytes, frame wants {6 + length})")
        return response_id, plain[6:]


class RpcReader:
    """Typed reader for a decompressed RpcStream answer, including string interning."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.off = 0
        self.id_to_str: dict[int, str] = {}
        self.next_id = 1

    def _take(self, count: int) -> bytes:
        if count < 0 or self.off + count > len(self.data):
            raise EOFError(f"need {count} bytes at {self.off}/{len(self.data)}")
        chunk = self.data[self.off : self.off + count]
        self.off += count
        return chunk

    def get_byte(self) -> int:
        return self._take(1)[0]

    def get_bool(self) -> bool:
        return self.get_byte() != 0

    def get_word(self) -> int:
        return struct.unpack(">H", self._take(2))[0]

    def get_int(self) -> int:
        return struct.unpack(">i", self._take(4))[0]

    def get_long(self) -> int:
        return struct.unpack(">q", self._take(8))[0]

    def get_date(self) -> datetime:
        return dotnet_ticks_to_datetime(self.get_long())

    def get_string(self) -> str:
        """RpcStream.GetString(): tag 0 = literal UTF-8 (interned), tag 1 = back-reference."""
        tag = self.get_byte()
        if tag == 0:
            length = self.get_int()
            value = self._take(length).decode("utf-8", "replace")
            self.id_to_str[self.next_id] = value
            self.next_id += 1
            return value
        if tag == 1:
            return self.id_to_str[self.get_int()]
        raise ValueError(f"Unknown RpcStream string compression tag 0x{tag:02x} at {self.off - 1}")

    def check_error(self) -> None:
        """Raise the server error when the answer's ok byte is 0."""
        if not self.get_bool():
            raise AtimtoError(self.get_string())

    def read_article(self) -> dict:
        """RpcClient.GetArticle() -> ServerArticle record."""
        return {
            "file_id": self.get_long(),
            "subject": self.get_string(),
            "author": self.get_string(),
            "size": self.get_long(),
            "date": self.get_date(),
            "total_parts": self.get_int(),
            "message_id": self.get_string(),
            "newsgroup": self.get_string(),
            "thread_id": self.get_long(),
            "complete": self.get_bool(),
            "is_upload_file": self.get_bool(),
        }

    def read_filegroup(self) -> dict:
        """RpcClient.GetThread() -> Filegroup record."""
        return {
            "filegroup_id": self.get_long(),
            "title": self.get_string(),
            "size": self.get_long(),
            "count_files": self.get_int(),
            "last_date": self.get_date(),
            "newsgroup": self.get_string(),
            "is_index": self.get_bool(),
            "is_nfo": self.get_bool(),
            "thread_type": self.get_int(),
            "num_comments": self.get_int(),
            "avg_rating": self.get_int(),
            "flags": self.get_int(),
        }

    def read_part(self) -> dict:
        """ServerPart record inside msgid / msgid_batch."""
        return {
            "part_num": self.get_int(),
            "size": self.get_int(),
            "message_id": self.get_string(),
        }

    def read_comment(self) -> dict:
        """RpcClient.GetComment() -> comment record with link/spam trailers."""
        comment = {
            "id": self.get_long(),
            "thread": self.get_long(),
            "author": self.get_string(),
            "text": self.get_string(),
            "lang": self.get_string(),
            "rating": self.get_int(),
            "created": self.get_date(),
            "color": self.get_int(),
            "img": self.get_int(),
            "audio": self.get_int(),
            "links": {},
            "spam": [],
        }
        while self.get_bool():
            comment["links"][self.get_string()] = self.read_filegroup()
        while self.get_bool():
            comment["spam"].append(self.get_string())
        return comment


class AtimtoClient:
    """Minimal Atimto RPC client: connect, hello, method calls.

    The hello is buffered at connect and flushed together with the first
    method call - one wire block, exactly as the Tangysoft capture shows.
    The server answers one call per connection and may hang up right after,
    so a call that hits EOF reconnects and replays once.
    """

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        timeout: float = ATIMTO_TIMEOUT,
        app_vers: str = DEFAULT_APP_VERS,
    ) -> None:
        self._host = host
        self._port = port
        self._timeout = timeout
        self._app_vers = (app_vers or "").strip() or DEFAULT_APP_VERS
        self._connect()

    def _connect(self) -> None:
        self._sock = socket.create_connection((self._host, self._port), timeout=self._timeout)
        self._sock.settimeout(self._timeout)
        self.str = AtimtoStream(self._sock)
        self.str.hello()  # buffered; rides along with the first call's flush

    def _replayable(self, action):
        """Run action(); when the server closed the connection, replay once."""
        try:
            return action()
        except ConnectionError:
            self.close()  # do not leak the socket
            self._connect()
            return action()

    def call(self, method: str, args: bytes = b"", **kwargs) -> bytes:
        """One method call; returns the decompressed answer payload."""

        def action() -> bytes:
            self.str.call(method, app_vers=self._app_vers, **kwargs)
            if args:
                self.str.args(args)
            self.str.flush()
            return self.str.read_raw_response()

        return self._replayable(action)

    def _structured(self, method: str, write_args, parse, **kwargs):
        """One method call with typed arguments and a typed RpcReader parse."""

        def action():
            self.str.call(method, app_vers=self._app_vers, **kwargs)
            write_args(self.str)
            self.str.flush()
            reader = RpcReader(self.str.read_raw_response())
            reader.check_error()
            return parse(reader)

        return self._replayable(action)

    def get_public_key(self) -> str:
        """The RSA public key (PEM) the server uses for login encoding."""

        def action() -> tuple[int, bytes]:
            self.str.call("get_publickey", app_vers=self._app_vers)
            self.str.flush()
            return self.str.read_response()

        response_id, payload = self._replayable(action)
        if response_id != RESULT_ID:
            raise AtimtoError(payload.decode("ascii", "replace"))
        return payload.decode("ascii", "replace")

    def search_files(
        self,
        query: str,
        category: str = "",
        more_results: bool = False,
        language: str = "en-US",
        is_generated: bool = False,
    ) -> list[dict]:
        """RpcClient.SearchFiles -> "search": String(q), StringA(cat), Bool, String(lang), Bool."""

        def write_args(stream: AtimtoStream) -> None:
            stream.string(query)
            stream.string_a(category)
            stream.boolean(more_results)
            stream.string(language)
            stream.boolean(is_generated)

        def parse(reader: RpcReader) -> list[dict]:
            articles = []
            while reader.get_bool():
                articles.append(reader.read_article())
            return articles

        return self._structured("search", write_args, parse)

    def search_files_system(
        self,
        query: str,
        category_id: int,
        more_results: bool = False,
        language: str = "en-US",
        is_generated: bool = False,
    ) -> list[dict]:
        """RpcClient.SearchFilesSystem -> "search_s": String(q), Int32(catId), Bool, String(lang), Bool."""

        def write_args(stream: AtimtoStream) -> None:
            stream.string(query)
            stream.int32(category_id)
            stream.boolean(more_results)
            stream.string(language)
            stream.boolean(is_generated)

        def parse(reader: RpcReader) -> list[dict]:
            articles = []
            while reader.get_bool():
                articles.append(reader.read_article())
            return articles

        return self._structured("search_s", write_args, parse)

    def search_files_virtual(
        self,
        query: str,
        groups: list[str],
        more_results: bool = False,
        language: str = "en-US",
        is_generated: bool = False,
    ) -> list[dict]:
        """RpcClient.SearchFilesVirtual -> "search_virtual".

        SendCategory sends a bool-terminated list inline: ``[Bool(1) StringA(group)]* Bool(0)``,
        then Bool(more) String(lang) Bool(isGen).
        """

        def write_args(stream: AtimtoStream) -> None:
            stream.string(query)
            for group in groups:
                stream.boolean(True)
                stream.string_a(group)
            stream.boolean(False)
            stream.boolean(more_results)
            stream.string(language)
            stream.boolean(is_generated)

        def parse(reader: RpcReader) -> list[dict]:
            articles = []
            while reader.get_bool():
                articles.append(reader.read_article())
            return articles

        return self._structured("search_virtual", write_args, parse)

    def search_filegroups(
        self,
        query: str,
        category: str = "",
        more_results: bool = False,
        language: str = "en-US",
        is_generated: bool = False,
    ) -> tuple[bool, list[dict]]:
        """RpcClient.SearchFilegroups -> "search_threads": the same 5 arguments as "search".

        Returns (more_results_flag, filegroups); the server caps at 400.
        """

        def write_args(stream: AtimtoStream) -> None:
            stream.string(query)
            stream.string_a(category)
            stream.boolean(more_results)
            stream.string(language)
            stream.boolean(is_generated)

        def parse(reader: RpcReader) -> tuple[bool, list[dict]]:
            is_more = reader.get_bool()
            filegroups = []
            while reader.get_bool():
                filegroups.append(reader.read_filegroup())
            return is_more, filegroups

        return self._structured("search_threads", write_args, parse)

    def get_thread_files(self, thread_id: int) -> tuple[dict | None, list[dict]]:
        """RpcClient.GetThreadFiles -> "thread_files": Int64(threadID)."""

        def write_args(stream: AtimtoStream) -> None:
            stream.long64(thread_id)

        def parse(reader: RpcReader) -> tuple[dict | None, list[dict]]:
            filegroup = reader.read_filegroup() if reader.get_bool() else None
            articles = []
            while reader.get_bool():
                articles.append(reader.read_article())
            return filegroup, articles

        return self._structured("thread_files", write_args, parse)

    def get_parts(self, file_id: int) -> list[dict]:
        """RpcClient.GetParts -> "msgid": Int64(fileID) -> list of ServerPart."""

        def write_args(stream: AtimtoStream) -> None:
            stream.long64(file_id)

        def parse(reader: RpcReader) -> list[dict]:
            _total = reader.get_int()
            parts = []
            while reader.get_bool():
                parts.append(reader.read_part())
            return parts

        return self._structured("msgid", write_args, parse)

    def get_parts_batch(self, file_ids: list[int]) -> dict[int, list[dict]]:
        """RpcClient.GetPartsBatch -> "msgid_batch": Int32(n) + n*Int64(fileID)."""

        def write_args(stream: AtimtoStream) -> None:
            stream.int32(len(file_ids))
            for file_id in file_ids:
                stream.long64(file_id)

        def parse(reader: RpcReader) -> dict[int, list[dict]]:
            result: dict[int, list[dict]] = {}
            while reader.get_bool():
                file_id = reader.get_long()
                _total = reader.get_int()
                parts = []
                while reader.get_bool():
                    parts.append(reader.read_part())
                result[file_id] = parts
            return result

        return self._structured("msgid_batch", write_args, parse)

    def get_comments(self, thread_id: int) -> list[dict]:
        """RpcClient.GetComments -> "get_comments": Int64(threadID) -> list of comments."""

        def write_args(stream: AtimtoStream) -> None:
            stream.long64(thread_id)

        def parse(reader: RpcReader) -> list[dict]:
            comments = []
            while reader.get_bool():
                comments.append(reader.read_comment())
            return comments

        return self._structured("get_comments", write_args, parse)

    def get_nfo(self, thread_id: int) -> tuple[bool, bytes]:
        """RpcClient.GetNfoFile -> "get_nfo": Int64(threadID) -> (has_nfo, content).

        Wire: Bool ok, Bool has_nfo, then the NFO as ByteArray (no NFO -> nothing follows).
        """

        def write_args(stream: AtimtoStream) -> None:
            stream.long64(thread_id)

        def parse(reader: RpcReader) -> tuple[bool, bytes]:
            # The ok byte was already consumed by _structured/check_error.
            if not reader.get_bool():  # has_nfo
                return False, b""
            length = reader.get_int()
            if not 0 <= length <= len(reader.data) - reader.off:
                return False, b""
            return True, reader._take(length)

        return self._structured("get_nfo", write_args, parse)

    def similar_filegroups(self, filegroup_id: int, max_count: int = 20, min_score: int = 0) -> list[dict]:
        """RpcClient.GetSimilarFilegroups -> "similar_filegroups": Int64, Int32, Int32."""

        def write_args(stream: AtimtoStream) -> None:
            stream.long64(filegroup_id)
            stream.int32(max_count)
            stream.int32(min_score)

        def parse(reader: RpcReader) -> list[dict]:
            # The ok byte was already consumed by _structured/check_error.
            filegroups = []
            while reader.get_bool():
                filegroups.append(reader.read_filegroup())
            return filegroups

        return self._structured("similar_filegroups", write_args, parse)

    def rarpwd_query_list(self, archive_hash: str) -> list[str]:
        """RpcClient.QueryRarPassword -> "rarpwd_query_list": String(hash) -> known passwords."""

        def write_args(stream: AtimtoStream) -> None:
            stream.string(archive_hash)

        def parse(reader: RpcReader) -> list[str]:
            passwords = []
            while reader.get_bool():
                passwords.append(reader.get_string())
            return passwords

        return self._structured("rarpwd_query_list", write_args, parse)

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------- #
#  Media-type heuristics (concept A3: from newsgroup + title only)
# ---------------------------------------------------------------------- #
def media_type_of(newsgroup: str, title: str) -> str:
    """Best-effort media type from the newsgroup name and title.

    Filegroups carry no usable ThreadType (always 1028 live) and no category
    tree, so the chip heuristic reads the group and the title. Unclassified
    stays visible as "other" - it never disappears silently.
    """
    group = (newsgroup or "").lower()
    subject = (title or "").lower()
    if any(token in group for token in ("e-book", "ebook", "books", "mobi", "epub")):
        return "books"
    if any(token in group for token in ("mp3", "audio", "sound", "flac", "lossless", "ogg", "aac")):
        return "audio"
    if "tv" in group or re.search(r"\bs\d{1,2}e\d{1,2}\b", subject):
        return "video"
    if any(
        token in group
        for token in ("movie", "divx", "xvid", "blu", "dvd", "x264", "x265", "hdtv", "video", "720p", "1080p", "2160p")
    ):
        return "video"
    if any(token in group for token in ("game", "wii", "switch", "psp", "nds", "3ds")) or subject.endswith(
        (".nsp", ".xci", ".wbfs", ".ciso")
    ):
        return "games"
    if any(token in group for token in ("pictures", "image", "photos", "comic")):
        return "images"
    if any(token in group for token in ("software", "pc", "mac", "unix", "linux", "windows")):
        return "software"
    return "other"


def is_erotic(newsgroup: str, title: str) -> bool:
    """Erotic flag for the hide-by-default filter (Tangysoft: FilterErotic=false)."""
    group = (newsgroup or "").lower()
    subject = (title or "").lower()
    return any(token in group for token in ("xxx", "erot", "barbarella")) or "erotic" in subject


# ---------------------------------------------------------------------- #
#  binsearch.info fallback (Tangysoft's external search provider)
# ---------------------------------------------------------------------- #
_AGE_TEXT_RE = re.compile(r"(\d+)\s*(minutes?|hours?|days?|weeks?|months?|years?)\b", re.IGNORECASE)
_AGE_UNITS = {
    "minute": timedelta(minutes=1),
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
    "week": timedelta(weeks=1),
    "month": timedelta(days=30),
    "year": timedelta(days=365),
}
_ROW_RE = re.compile(r'<tr><td class="break-keep".*?</tr>', re.DOTALL)
_ID_RE = re.compile(r'href="/details/([^"?]+)"')
_SUBJECT_RE = re.compile(r'href="/details/[^"?]+"[^>]*>(.*?)</a>', re.DOTALL)
_SIZE_RE = re.compile(r'bg-white">([^<]+)</span>')
_GROUP_RE = re.compile(r'href="/search\?group=([^"]+)"')
_AGE_RE = re.compile(r'<td class="min-w-20">([^<]+)</td>')
_TAG_RE = re.compile(r"<[^>]+>")


def _parse_age_text(text: str) -> datetime:
    """Parse binsearch age labels ("12 hours") into a timestamp."""
    match = _AGE_TEXT_RE.search(text or "")
    if not match:
        return UNKNOWN_AGE
    unit = _AGE_UNITS[match.group(2).lower().rstrip("s")]
    return datetime.now(timezone.utc) - unit * int(match.group(1))


def parse_binsearch_rows(page: str) -> list[dict]:
    """Extract the result rows from a binsearch.info search page."""
    page = re.sub(r"<!--.*?-->", "", page)
    rows = []
    for row in _ROW_RE.findall(page):
        id_match = _ID_RE.search(row)
        if not id_match:
            continue
        subject_match = _SUBJECT_RE.search(row)
        size_match = _SIZE_RE.search(row)
        group_match = _GROUP_RE.search(row)
        age_match = _AGE_RE.search(row)
        rows.append(
            {
                "id": id_match.group(1),
                # Strip markup before unescaping: Cloudflare wraps e-mail
                # addresses in the subject link in a span, while real subjects
                # carry escaped text like "&lt;TOWN&gt;" that must survive.
                "subject": html_lib.unescape(_TAG_RE.sub("", subject_match.group(1))).strip() if subject_match else "",
                "size": size_match.group(1).strip() if size_match else "",
                "group": html_lib.unescape(group_match.group(1)) if group_match else "",
                "age": age_match.group(1).strip() if age_match else "",
            }
        )
    return rows


# ---------------------------------------------------------------------- #
#  The indexer
# ---------------------------------------------------------------------- #
_HOST_PORT_RE = re.compile(r"^(?P<host>[^:/]+)(:(?P<port>\d+))?$")
"""Host with optional ":port" suffix."""

_PASSWORD_RE = re.compile(
    # The en/em dashes are deliberate password separators
    r"\b(?:pass(?:wort|word)?|kennwort|pw|pwd)\b\s*(?:[:=]\s*|\s+[:=–—-]\s*)(\S{2,40})",  # noqa: RUF001
    re.IGNORECASE,
)
"""Password hint regex (concept E3): a word-bounded keyword and a real
separator are mandatory, so "passt super", "password-protected" and
"bypass: foo" yield nothing while "PW: foo123", "Passwort = bar" or
"Passwort - bar" do. Questions, URLs and filler words are rejected
after the match."""

_PASSWORD_JUNK_RE = re.compile(r"[?,;.!)]$")


def _clean_password(value: str) -> str:
    """Normalize a regex-captured password hint; "" means reject."""
    value = _PASSWORD_JUNK_RE.sub("", value.strip())
    if len(value) < 2 or "@" in value or value.lower().startswith("http"):
        return ""
    return value


def nzb_file_name(title: str) -> str:
    """Filesystem-safe NZB job name from a release title."""
    return re.sub(r'[\\/:*?"<>|]', "_", title).strip() or "atimto-release"


def _xml_escape(value: str) -> str:
    """Escape for NZB XML; control characters (< 0x20) vanish - Usenet subjects carry them."""
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", value or "")
    return html_lib.escape(value, quote=True)


class AtimtoIndexer:
    """One Atimto (UseNeXT) indexer.

    Search runs over the Atimto binary RPC protocol - the same wire Tangysoft
    speaks, with a configurable AppVers gate, so Atimto cannot tell SABnzbd
    apart. When the RPC endpoint is unreachable or rejects the client, search
    falls back to binsearch.info, Tangysoft's first external search provider.

    Beyond search the indexer serves the File-First concept: release details
    (file list, NFO, comments), similar releases, NZB building for the
    internal grab, and password hints from comments/NFO.
    """

    kind = "atimto"

    def __init__(
        self, name: str, host: str = DEFAULT_HOST, port: int | None = None, app_vers: str | None = None
    ) -> None:
        self.name = name
        self.capped = False
        self.fallback = False
        host = (host or "").strip() or DEFAULT_HOST
        # Accept "host", "host:port" and an http(s):// prefix (the prefix means
        # nothing for the raw TCP protocol, but users may type it anyway)
        host = re.sub(r"^https?://", "", host, flags=re.IGNORECASE).rstrip("/")
        match = _HOST_PORT_RE.match(host)
        if match:
            host = match.group("host")
            port = int(match.group("port")) if match.group("port") else port
        self.host = host or DEFAULT_HOST
        self.port = port or DEFAULT_PORT
        self.app_vers = (app_vers or "").strip() or DEFAULT_APP_VERS
        self.baselink = get_base_url(BINSEARCH_URL)

    def _client(self) -> AtimtoClient:
        return AtimtoClient(self.host, self.port, app_vers=self.app_vers)

    # ------------------------------------------------------------------ #
    #  Indexer protocol (nzbsearch.Indexer compatible)
    # ------------------------------------------------------------------ #
    def test(self):
        """Verify that the Atimto endpoint answers RPC calls carrying our AppVers.

        get_publickey bypasses the AppVers gate, so it cannot catch a stale
        ``app_vers``; a real (cheap) gated call can - the server rejects the
        old client with "Client is too old." on every gated call.
        """
        client = None
        try:
            client = self._client()
            try:
                client.get_thread_files(1)
            except AtimtoError as error:
                if "too old" in str(error):
                    raise IndexerError(f"Atimto server {self.host} rejects app_vers {self.app_vers!r}") from error
                # Any other protocol answer proves the gate passed.
        except (OSError, AtimtoError) as error:
            if isinstance(error, IndexerError):
                raise
            raise IndexerError(f"Cannot reach Atimto server {self.host}: {error}") from error
        finally:
            if client is not None:
                client.close()
        return True

    def get_categories(self) -> list:
        """Atimto and binsearch expose no Newznab category tree."""
        return []

    def search(self, text: str, category_ids: tuple = ()) -> tuple[list[SearchResult], int | None]:
        """Search over the Atimto RPC protocol, falling back to binsearch.info.

        An empty query is the "currently popular" discover search (concept
        A1): the server answers with ~400 recent releases without a query,
        so an empty text searches instead of returning nothing. Binsearch
        stays the fallback for real queries only - it has no discover list.

        category_ids are ignored: neither the Atimto search call nor the
        binsearch link of Tangysoft carries a category filter. The server
        caps a query at 400 filegroups; ``capped`` reports that to the UI.
        """
        text = (text or "").strip()
        self.capped = False
        self.fallback = False
        client = None
        try:
            client = self._client()
            is_more, filegroups = client.search_filegroups(text)
        except (OSError, AtimtoError) as error:
            logging.debug("Atimto indexer %s: RPC search failed: %s", self.name, error)
            if not text:
                # Discover has no binsearch fallback: report the failure
                # instead of an empty-but-successful search.
                raise AtimtoError(f"Discover search failed: {error}") from error
            self.fallback = True
            return self._binsearch_search(text)
        finally:
            if client is not None:
                client.close()
        results = [self._filegroup_result(filegroup) for filegroup in filegroups[:MAX_RESULTS]]
        self.capped = bool(is_more) or len(filegroups) >= MAX_RESULTS
        return results, len(results) or None

    def _filegroup_result(self, filegroup: dict) -> SearchResult:
        """Normalize one Atimto filegroup into a SearchResult (concept A3)."""
        age = filegroup.get("last_date")
        if age is not None and age.tzinfo is None:
            age = age.replace(tzinfo=timezone.utc)
        return SearchResult(
            title=filegroup.get("title") or "",
            url="",  # Atimto jobs are grabbed through the internal grab endpoint
            baselink="",
            size_str=to_units(filegroup.get("size", 0), "B"),
            age=age.astimezone(timezone.utc) if age else UNKNOWN_AGE,
            age_ts=int(age.timestamp()) if age else 0,
            category=filegroup.get("newsgroup") or "",
            filegroup_id=filegroup.get("filegroup_id"),
            size=filegroup.get("size", 0),
            count_files=filegroup.get("count_files", 0),
            has_nfo=bool(filegroup.get("is_nfo")),
            num_comments=filegroup.get("num_comments", 0),
            media_type=media_type_of(filegroup.get("newsgroup"), filegroup.get("title")),
            erotic=is_erotic(filegroup.get("newsgroup"), filegroup.get("title")),
            password=None,  # filegroups carry no password field
            has_par2=None,
            complete=None,
            result_id=str(filegroup.get("filegroup_id", "")),
            kind="atimto",
        )

    # ------------------------------------------------------------------ #
    #  Release detail, similar releases, NZB building, password hints
    # ------------------------------------------------------------------ #
    def detail(self, filegroup_id: int) -> dict:
        """Everything the detail area shows for one release (concept A6).

        thread_files + get_nfo + get_comments. Each RPC may get its own
        connection (the server answers one call per connection).
        """
        client = self._client()
        try:
            filegroup, articles = client.get_thread_files(filegroup_id)
        finally:
            client.close()
        # NFO and comments are a bonus: a failing RPC must not wipe the
        # file list with them.
        has_nfo, nfo_bytes = False, b""
        comments: list[dict] = []
        try:
            client = self._client()
            try:
                has_nfo, nfo_bytes = client.get_nfo(filegroup_id)
                comments = client.get_comments(filegroup_id)
            finally:
                client.close()
        except (OSError, AtimtoError) as error:
            logging.debug("Atimto indexer %s: NFO/comments for %s failed: %s", self.name, filegroup_id, error)
        filegroup = filegroup or {}
        files = [
            {
                "file_id": article["file_id"],
                "name": article["subject"],
                "size": article["size"],
                "size_str": to_units(article.get("size", 0), "B"),
                "parts": article["total_parts"],
                "complete": article["complete"],
                "is_upload": article["is_upload_file"],
                "newsgroup": article["newsgroup"],
            }
            for article in articles
        ]
        return {
            "filegroup_id": filegroup_id,
            "title": filegroup.get("title", ""),
            "size": filegroup.get("size", 0),
            "count_files": filegroup.get("count_files", len(files)),
            "newsgroup": filegroup.get("newsgroup", ""),
            "media_type": media_type_of(filegroup.get("newsgroup"), filegroup.get("title")),
            "files": files,
            # The subject can continue after the file name ("... .par2 yEnc
            # (1/10)"), so match the extension as a token, not the end.
            "has_par2": any(re.search(r"\.par2\b", file.get("name", ""), re.IGNORECASE) for file in files),
            "nfo": nfo_bytes.decode("utf-8", "replace") if has_nfo else "",
            "comments": [
                {
                    "author": comment["author"],
                    "text": comment["text"],
                    "lang": comment["lang"],
                    "rating": comment["rating"],
                    "created": comment["created"].isoformat() if comment.get("created") else "",
                }
                for comment in comments
            ],
        }

    def similar(self, filegroup_id: int, max_count: int = 20) -> list[dict]:
        """Similar releases via similar_filegroups (concept A6, lazy on open)."""
        client = self._client()
        try:
            filegroups = client.similar_filegroups(filegroup_id, max_count=max_count)
        finally:
            client.close()
        return [
            {
                "filegroup_id": filegroup.get("filegroup_id"),
                "title": filegroup.get("title", ""),
                "size": filegroup.get("size", 0),
                "size_str": to_units(filegroup.get("size", 0), "B"),
                "count_files": filegroup.get("count_files", 0),
                "newsgroup": filegroup.get("newsgroup", ""),
                "age_ts": int(filegroup["last_date"].timestamp()) if filegroup.get("last_date") else 0,
                "media_type": media_type_of(filegroup.get("newsgroup"), filegroup.get("title")),
            }
            for filegroup in filegroups
        ]

    def build_nzb(self, filegroup_id: int, file_ids: list[int] | None = None) -> tuple[bytes, str]:
        """thread_files + msgid_batch -> a complete NZB (concept B3).

        msgid_batch runs in chunks of NZB_PARTS_CHUNK; files without segments
        are filtered out (they would stall the queue as empty jobs). When
        ``file_ids`` is given, only those files are grabbed (the detail
        area's file selection, concept A6); None grabs the whole release.
        """
        client = self._client()
        try:
            filegroup, articles = client.get_thread_files(filegroup_id)
            if file_ids:
                wanted = set(file_ids)
                articles = [article for article in articles if article["file_id"] in wanted]
            parts_by_file: dict[int, list[dict]] = {}
            file_ids_with_parts = [article["file_id"] for article in articles]
            for start in range(0, len(file_ids_with_parts), NZB_PARTS_CHUNK):
                parts_by_file.update(client.get_parts_batch(file_ids_with_parts[start : start + NZB_PARTS_CHUNK]))
        finally:
            client.close()

        title = (filegroup or {}).get("title") or f"Atimto-Release {filegroup_id}"
        # XML comments may not contain "--", and Usenet titles love it.
        comment_title = re.sub(r"-{2,}", "-", title)
        out = [
            '<?xml version="1.0" encoding="UTF-8"?>\n',
            '<!DOCTYPE nzb PUBLIC "-//newzBin//DTD NZB 1.1//EN" "http://www.newzbin.com/DTD/nzb/nzb-1.1.dtd">\n',
            '<nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">\n',
            f"<!-- Atimto thread {filegroup_id}: {_xml_escape(comment_title)} -->\n",
        ]
        used = 0
        for article in articles:
            parts = sorted(parts_by_file.get(article["file_id"], []), key=lambda part: part["part_num"])
            if not parts:
                continue  # 0-segment files would stall the queue
            used += 1
            epoch = int(article["date"].timestamp())
            out.append(
                f'<file poster="{_xml_escape(article["author"])}" date="{epoch}" '
                f'subject="{_xml_escape(article["subject"])}">\n'
                f'<groups><group>{_xml_escape(article["newsgroup"])}</group></groups>\n'
                "<segments>"
            )
            for part in parts:
                out.append(
                    f'<segment bytes="{part["size"]}" number="{part["part_num"]}">'
                    # The codec's message ids carry <...>; SABnzbd's NNTP layer
                    # adds the brackets itself, so the NZB stores the bare id
                    f'{_xml_escape(part["message_id"].strip("<>"))}</segment>'
                )
            out.append("</segments>\n</file>\n")
        if not used:
            raise AtimtoError(f"Atimto thread {filegroup_id} has no files with segments")
        out.append("</nzb>\n")
        return "".join(out).encode("utf-8"), nzb_file_name(title) + ".nzb"

    def password_candidates(self, filegroup_id: int, limit: int = 5) -> list[dict]:
        """Password hints from comments + NFO (concept E3, anonymous).

        Only called when the release looks encrypted; returns at most ``limit``
        candidates, each ``{"password": ..., "source": "nfo"|"comment"}``.
        """
        client = self._client()
        try:
            has_nfo, nfo_bytes = client.get_nfo(filegroup_id)
            comments = client.get_comments(filegroup_id)
        finally:
            client.close()
        texts: list[tuple[str, str]] = []
        if has_nfo and nfo_bytes:
            texts.append(("nfo", nfo_bytes.decode("utf-8", "replace")))
        texts.extend(("comment", comment["text"]) for comment in comments)
        return self._password_candidates(texts, limit)

    def hints_from_detail(self, detail: dict, limit: int = 5) -> list[dict]:
        """The same candidates, extracted from an already-fetched ``detail()``.

        The UI always asks for hints together with the detail, so the NFO and
        comments are in hand; re-fetching them would double the RPC round
        trips (Neon review).
        """
        texts: list[tuple[str, str]] = []
        if detail.get("nfo"):
            texts.append(("nfo", detail["nfo"]))
        texts.extend(("comment", comment.get("text", "")) for comment in detail.get("comments", []))
        return self._password_candidates(texts, limit)

    def _password_candidates(self, texts: list[tuple[str, str]], limit: int) -> list[dict]:
        candidates = []
        seen: set[str] = set()
        for source, text in texts:
            for match in _PASSWORD_RE.finditer(text):
                password = _clean_password(match.group(1))
                if password and password.lower() not in seen:
                    seen.add(password.lower())
                    candidates.append({"password": password, "source": source})
                if len(candidates) >= limit:
                    return candidates
        return candidates

    # ------------------------------------------------------------------ #
    #  Internals
    # ------------------------------------------------------------------ #
    def _binsearch_search(self, text: str) -> tuple[list[SearchResult], int | None]:
        """Scrape binsearch.info - Tangysoft's external search provider."""
        url = BINSEARCH_SEARCH_URL.format(query=urllib.parse.quote(text), max_results=SEARCH_LIMIT)
        headers = {"User-Agent": f"SABnzbd/{sabnzbd.__version__}"}
        logging.debug("Atimto indexer %s: falling back to %s", self.name, url)
        try:
            response = requests.get(
                url,
                headers=headers,
                timeout=DEFAULT_TIMEOUT,
                verify=bool(sabnzbd.cfg.enable_https_verification()),
            )
            response.raise_for_status()
        except requests.RequestException as error:
            raise IndexerError(f"Cannot reach binsearch.info: {error}") from error

        results = []
        for row in parse_binsearch_rows(response.text):
            if not row["subject"]:
                continue
            age_dt = _parse_age_text(row["age"])
            results.append(
                SearchResult(
                    title=row["subject"],
                    url=f"{BINSEARCH_URL}/nzb?id={urllib.parse.quote(row['id'])}",
                    baselink=self.baselink,
                    size=int_conv_size(row["size"]),
                    size_str=to_units(int_conv_size(row["size"]), "B"),
                    age=age_dt,
                    age_ts=int(age_dt.timestamp()) if age_dt else 0,
                    category=row["group"],
                    media_type=media_type_of(row["group"], row["subject"]),
                    erotic=is_erotic(row["group"], row["subject"]),
                    details_url=f"{BINSEARCH_URL}/nzb?id={urllib.parse.quote(row['id'])}".replace(
                        "/nzb?id=", "/details/"
                    ),
                    password=None,
                    kind="atimto",  # the Atimto indexer's fallback; grabbed via its url
                )
            )
        return results, len(results) or None


def int_conv_size(size_text: str) -> int:
    """Parse a binsearch size label ("335.67KB", "1.4 GB") into bytes."""
    match = re.match(r"([\d.]+)\s*([KMGT]?B)", (size_text or "").strip(), re.IGNORECASE)
    if not match:
        return 0
    value = float(match.group(1))
    factors = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4}
    return int(value * factors[match.group(2).upper()])
