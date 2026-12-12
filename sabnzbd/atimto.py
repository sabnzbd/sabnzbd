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
  * Method-call envelope: ``StringA(method) Int32(91) Int32(0)
    String(UTF-16BE, OS name) Bool(compression) Int32(1) Int32(0) [args]``
    followed by the method arguments.
  * Server -> Client: ``[Word id][Int32 len][payload]`` - plain or wrapped in
    one gzip member (the client detects that from the wire; a call with the
    compression flag set usually gets the gzipped form). ``id`` 0x0100 =
    result, 0x0000 = error whose payload is ASCII ``"N- message"``.
  * Values are big endian: Word = 2 bytes, Int = 4 bytes, Long = 8 bytes,
    Bool = 1 byte, String = ``[Int32 char length][UTF-16BE]``, StringA =
    ``[Int32 length][ASCII]``, Date = 8-byte .NET ticks, ByteArray =
    ``[Int32 length][raw bytes]``.

Current server (2026): the handshake and ``get_publickey`` /
``get_server_list`` are answered, every other call gets
``"4- Client is too old."`` ("Diese Version wird nicht mehr unterstuetzt,
bitte aktualisieren.") - Tangysoft 0.3 itself gets the same verdict. The
indexer therefore falls back to binsearch.info, the first external search
provider of Tangysoft's own ``SearchServer.List``, whenever the internal
Atimto search is rejected.
"""

from __future__ import annotations

import base64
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
from sabnzbd.nzbsearch import DEFAULT_TIMEOUT, IndexerError, SearchResult, UNKNOWN_AGE

DEFAULT_HOST = "search.usenext.de"
DEFAULT_PORT = 443
"""Atimto RPC endpoint (server key "searchserver" in Tangysoft's UrlMapping)."""

RESULT_ID = 0x0100
"""Response id marking a successful result."""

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

DOTNET_EPOCH_TICKS = 621355968000000000
"""Offset of the Unix epoch in .NET ticks (100 ns units since 0001-01-01)."""

BINSEARCH_URL = "https://binsearch.info"
"""Fallback search provider - Tangysoft SearchServer.List id 2."""

# Same parameters as Tangysoft's own external search link:
# http://binsearch.info/?q=#&max=25&adv_age=7&server=
BINSEARCH_SEARCH_URL = BINSEARCH_URL + "/?q={query}&max={max_results}&adv_age=7&server="
BINSEARCH_MAX_RESULTS = 25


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
        """``0xFF 0x01`` + payload -> plaintext bytes (table evolves)."""
        out = bytearray()
        table = self._table
        for index, value in enumerate(wire[2:]):
            slot = index % 20
            plain = value ^ table[slot]
            out.append(plain)
            table[slot] = (table[slot] + plain) & 0xFF
        return bytes(out)


class AtimtoError(Exception):
    """A server-side error response (id 0x0000), e.g. "4- Client is too old."."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message
        code = message.split("-", 1)[0]
        self.code = int(code) if code.isdigit() else None


class AtimtoStream:
    """RpcStream equivalent: typed writers, flush, and response reading."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._keystream = Keystream()
        self._out = bytearray()
        self._in = bytearray()

    # ------------------------------------------------------------------ #
    #  Writers (buffered until flush)
    # ------------------------------------------------------------------ #
    def int32(self, value: int) -> None:
        self._out += struct.pack(">i", value)

    def word(self, value: int) -> None:
        self._out += struct.pack(">H", value)

    def int64(self, value: int) -> None:
        self._out += struct.pack(">q", value)

    def boolean(self, value: bool) -> None:
        self._out += bytes((1 if value else 0,))

    def string(self, value: str) -> None:
        self._out += struct.pack(">i", len(value)) + value.encode("utf-16-be")

    def string_a(self, value: str) -> None:
        encoded = value.encode("ascii")
        self._out += struct.pack(">i", len(encoded)) + encoded

    def bytes_field(self, value: bytes) -> None:
        self._out += struct.pack(">i", len(value)) + value

    def date(self, value: datetime) -> None:
        ticks = int(value.timestamp() * 1e7) + DOTNET_EPOCH_TICKS
        self.int64(ticks)

    def args(self, data: bytes) -> None:
        """Append already-encoded method arguments to the current block."""
        self._out += data

    def encode_string(self, value: str) -> bytes:
        """Encode one String field on its own (for argument lists)."""
        return struct.pack(">i", len(value)) + value.encode("utf-16-be")

    def hello(self) -> None:
        """Buffer the 26-byte hello; it is flushed with the first call's block."""
        self.int32(5)  # protocol version; the server knows 3, 4 and 5
        self.int32(255)  # encoding feature flag
        self.word(3)  # followed by exactly 3 Int32 zeros
        self.int32(0)
        self.int32(0)
        self.int32(0)
        self.int32(1)

    def call(self, method: str, os_name: str = "Windows", version: int = 91, compression: bool = True) -> None:
        """Buffer the method-call envelope (arguments come after, via args())."""
        self.string_a(method)
        self.int32(version)
        self.int32(0)  # must be 0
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

    def _recv_into_in(self) -> None:
        chunk = self._sock.recv(65536)
        if not chunk:
            raise ConnectionError("Atimto server closed the connection")
        self._in.extend(chunk)

    def _take(self, count: int) -> bytes:
        while len(self._in) < count:
            self._recv_into_in()
        out = bytes(self._in[:count])
        del self._in[:count]
        return out

    def _peek(self, count: int) -> bytes:
        while len(self._in) < count:
            self._recv_into_in()
        return bytes(self._in[:count])

    def read_response(self) -> tuple[int, bytes]:
        """Read one ``[Word id][Int32 len][payload]`` response.

        The server sends that envelope either plain or wrapped in a single
        gzip member (depending on the call's compression flag, and apparently
        also on the protocol version); detect it from the wire. Whatever
        follows the member stays buffered for the next response.
        """
        if self._peek(2) == b"\x1f\x8b":
            decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
            plain = bytearray()
            while not decompressor.eof:
                if not self._in:
                    self._recv_into_in()
                plain += decompressor.decompress(bytes(self._in))
                self._in.clear()
                if decompressor.unused_data:
                    self._in.extend(decompressor.unused_data)
        else:
            plain = self._take(6)
            length = struct.unpack(">i", plain[2:6])[0]
            if length > 0:
                plain += self._take(length)
        response_id = struct.unpack(">H", plain[:2])[0]
        length = struct.unpack(">i", plain[2:6])[0]
        return response_id, bytes(plain[6 : 6 + length])


class AtimtoClient:
    """Minimal Atimto RPC client: connect, hello, method calls.

    The hello is buffered at connect and flushed together with the first
    method call - one wire block, exactly as the Tangysoft capture shows.
    The 2026 server answers one call per connection and then closes it, so
    ``call`` reconnects and replays on EOF - the Tangysoft client does the
    same ("client auto-reconnects").
    """

    def __init__(self, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, timeout: float = DEFAULT_TIMEOUT) -> None:
        self._host = host
        self._port = port
        self._timeout = timeout
        self._connect()

    def _connect(self) -> None:
        self._sock = socket.create_connection((self._host, self._port), timeout=self._timeout)
        self._sock.settimeout(self._timeout)
        self.str = AtimtoStream(self._sock)
        self.str.hello()  # buffered; rides along with the first call's flush

    def call(self, method: str, args: bytes = b"", **kwargs) -> tuple[int, bytes]:
        """One method call; returns (id, payload), reconnecting on server close."""
        try:
            self._send(method, args, **kwargs)
            return self.str.read_response()
        except ConnectionError:
            self._connect()
            self._send(method, args, **kwargs)
            return self.str.read_response()

    def _send(self, method: str, args: bytes, **kwargs) -> None:
        self.str.call(method, **kwargs)
        if args:
            self.str.args(args)
        self.str.flush()

    def get_public_key(self) -> str:
        """The RSA public key (PEM) the server uses for login encoding."""
        response_id, payload = self.call("get_publickey")
        if response_id != RESULT_ID:
            raise AtimtoError(payload.decode("ascii", "replace"))
        return payload.decode("ascii")

    def search(self, query: str, category: str = "all", language: str = "en-US") -> tuple[int, bytes]:
        """The internal Atimto file search: search(String, String, String)."""
        args = b"".join(self.str.encode_string(value) for value in (query, category, language))
        return self.call("search", args)

    def login(self, login_encoded: str, password_encoded: str) -> tuple[int, bytes]:
        """Login with RSA-encoded credentials (see encode_credentials)."""
        args = self.str.encode_string(login_encoded) + self.str.encode_string(password_encoded)
        return self.call("login", args)

    def get_server_list(self) -> tuple[int, bytes]:
        """The NNTP server list (RpcClient.GetServerList's wire call).

        The raw wire answers it with "4- Client is too old." in 2026, while
        the real client's GetServerList (encrypted IL, unknown transport)
        still delivered the three UseNeXT servers - kept for protocol
        completeness, not used by the indexer.
        """
        return self.call("get_server_list")

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


def encode_credentials(public_key_pem: str, login: str, password: str) -> tuple[str, str]:
    """RSA-encrypt login and password with the server's public key.

    Tangysoft's Account.LoginEncoded / Account.PasswordEncoded are
    RSA-1024 (PKCS#1 v1.5) base64 blocks of the credentials.
    """
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.serialization import load_pem_public_key

    key = load_pem_public_key(public_key_pem.encode("ascii"))
    encoded = []
    for value in (login, password):
        encrypted = key.encrypt(value.encode("utf-8"), padding.PKCS1v15())
        encoded.append(base64.b64encode(encrypted).decode("ascii"))
    return encoded[0], encoded[1]


# ---------------------------------------------------------------------- #
#  Search response decoding
# ---------------------------------------------------------------------- #
def _ticks_to_datetime(ticks: int) -> datetime:
    try:
        return datetime.fromtimestamp((ticks - DOTNET_EPOCH_TICKS) / 1e7, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return UNKNOWN_AGE


def _decode_search_results(payload: bytes, baselink: str) -> list[SearchResult]:
    """Decode a successful search response into search results.

    Speculative: the 2026 server rejects every call but get_publickey, so no
    successful search response was ever captured. Assumed layout, matching
    the field order of Tangysoft's Article class: ``[Int32 count]`` followed
    by ``count`` articles of
    ``String(MessageID) String(Subject) String(Author) String(FullAuthor)
    Long(date ticks) Int(size) String(newsgroup)``.
    """
    offset = 0

    def take_int32() -> int:
        nonlocal offset
        value = struct.unpack(">i", payload[offset : offset + 4])[0]
        offset += 4
        return value

    def take_int64() -> int:
        nonlocal offset
        value = struct.unpack(">q", payload[offset : offset + 8])[0]
        offset += 8
        return value

    def take_string() -> str:
        nonlocal offset
        char_count = take_int32()
        value = payload[offset : offset + char_count * 2].decode("utf-16-be", "replace")
        offset += char_count * 2
        return value

    try:
        article_count = take_int32()
    except struct.error:
        return []
    if article_count < 0 or article_count > 10000:
        return []

    results = []
    for _ in range(article_count):
        try:
            message_id = take_string()
            subject = take_string()
            author = take_string()
            full_author = take_string()
            date_ticks = take_int64()
            size = take_int32()
            newsgroup = take_string()
        except (struct.error, UnicodeDecodeError):
            break
        results.append(
            SearchResult(
                title=subject,
                # An NZB needs GetParts(fileID); dormant until the server
                # answers protocol-5 calls again.
                url="",
                baselink=baselink,
                size_str=to_units(size, "B"),
                age=_ticks_to_datetime(date_ticks),
                category=newsgroup,
                details_url="",
                password=False,
            )
        )
        del message_id, author, full_author  # kept for a future GetParts path
    return results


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
                "subject": html_lib.unescape(subject_match.group(1)).strip() if subject_match else "",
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


class AtimtoIndexer:
    """One Atimto (UseNeXT) indexer.

    Search first runs over the Atimto binary RPC protocol - the same wire
    Tangysoft speaks, so Atimto cannot tell SABnzbd apart. The current server
    answers every call but ``get_publickey`` with "4- Client is too old."
    (Tangysoft 0.3 itself gets the same verdict), so results fall back to
    binsearch.info, Tangysoft's first external search provider.
    """

    def __init__(self, name: str, host: str = DEFAULT_HOST, port: int | None = None) -> None:
        self.name = name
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
        self.baselink = get_base_url(BINSEARCH_URL)

    # ------------------------------------------------------------------ #
    #  Indexer protocol (nzbsearch.Indexer compatible)
    # ------------------------------------------------------------------ #
    def test(self):
        """Verify that the Atimto RPC endpoint answers the protocol handshake."""
        client = None
        try:
            client = AtimtoClient(self.host, self.port)
            public_key = client.get_public_key()
        except (OSError, AtimtoError) as error:
            if client is not None:
                client.close()
            raise IndexerError(f"Cannot reach Atimto server {self.host}: {error}") from error
        client.close()
        if not public_key.startswith("-----BEGIN"):
            raise IndexerError(f"Atimto server {self.host} returned no public key")
        return True

    def get_categories(self) -> list:
        """Atimto and binsearch expose no Newznab category tree."""
        return []

    def search(self, text: str, category_ids: tuple = ()) -> tuple[list[SearchResult], int | None]:
        """Search the Atimto RPC protocol; fall back to binsearch.info."""
        text = (text or "").strip()
        if not text:
            return [], None
        rpc_results = self._rpc_search(text)
        if rpc_results:
            logging.debug("Atimto indexer %s: RPC search returned %s results", self.name, len(rpc_results))
            return rpc_results, None
        # category_ids are ignored: neither the Atimto search call nor the
        # binsearch link of Tangysoft carries a category filter.
        return self._binsearch_search(text)

    # ------------------------------------------------------------------ #
    #  Internals
    # ------------------------------------------------------------------ #
    def _rpc_search(self, text: str) -> list[SearchResult]:
        """One Atimto search call; [] when the server rejects it or fails."""
        client = None
        try:
            client = AtimtoClient(self.host, self.port)
            response_id, payload = client.search(text)
        except (OSError, AtimtoError) as error:
            logging.debug("Atimto indexer %s: RPC search failed: %s", self.name, error)
            return []
        finally:
            if client is not None:
                client.close()
        if response_id != RESULT_ID:
            logging.debug("Atimto indexer %s: search rejected: %r", self.name, payload[:80])
            return []
        return _decode_search_results(payload, get_base_url(self.host))

    def _binsearch_search(self, text: str) -> tuple[list[SearchResult], int | None]:
        """Scrape binsearch.info - Tangysoft's external search provider."""
        url = BINSEARCH_SEARCH_URL.format(query=urllib.parse.quote(text), max_results=BINSEARCH_MAX_RESULTS)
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
            results.append(
                SearchResult(
                    title=row["subject"],
                    url=f"{BINSEARCH_URL}/nzb?id={urllib.parse.quote(row['id'])}",
                    baselink=self.baselink,
                    size_str=row["size"],
                    age=_parse_age_text(row["age"]),
                    category=row["group"],
                    details_url=f"{BINSEARCH_URL}/details/{row['id']}",
                    password=False,
                )
            )
        return results, len(results) or None
