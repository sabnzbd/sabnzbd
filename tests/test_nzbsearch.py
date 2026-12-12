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
tests.test_nzbsearch - Testing sabnzbd.nzbsearch and sabnzbd.atimto
"""

import json
import os
import struct
import xml.etree.ElementTree as ET
import zlib
from dataclasses import fields
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from pytest_httpserver import HTTPServer
from starlette.datastructures import QueryParams
from werkzeug import Response

import sabnzbd.api as api
import sabnzbd.atimto as atimto
import sabnzbd.config as config
import sabnzbd.interface as interface
import sabnzbd.nzbsearch as nzbsearch
from sabnzbd.misc import get_base_url
from tests.testhelper import SAB_DATA_DIR, run_async


def _data(name: str) -> bytes:
    with open(os.path.join(SAB_DATA_DIR, name), "rb") as f:
        return f.read()


def _make_indexer_config(
    name: str, httpserver: HTTPServer, mount: str = "", api_key: str = "KEY"
) -> config.ConfigIndexer:
    return config.ConfigIndexer(
        name,
        {
            "host": httpserver.url_for(mount).rstrip("/"),
            "api_path": "/api",
            "api_key": api_key,
            "enable": True,
        },
    )


def _make_indexer(name: str, httpserver: HTTPServer, mount: str = "", api_key: str = "KEY") -> nzbsearch.Indexer:
    return nzbsearch.indexer_from_config(_make_indexer_config(name, httpserver, mount, api_key))


def _route(httpserver: HTTPServer, mount: str, results_file: str):
    """Answer t=caps and t=search for one mounted indexer path"""

    def handler(request):
        function = request.args.get("t")
        if function == "caps":
            return Response(_data("nzbsearch_caps.xml"), content_type="application/xml")
        if function == "search":
            return Response(_data(results_file), content_type="application/rss+xml")
        return Response("<error code='202' description='No such function'/>", status=200)

    httpserver.expect_request(mount + "/api").respond_with_handler(handler)


class TestUrlBuilder:
    def test_base_domain_accepts_scheme_less_host(self):
        assert get_base_url("api.example.com") == "example.com"

    def test_adds_scheme_and_path(self):
        indexer = nzbsearch.Indexer("x", "api.example.com", "api", "K")
        url = indexer._build_url(t="search", apikey="K", q="x y")
        assert url.startswith("https://api.example.com/api?")
        assert "t=search" in url and "apikey=K" in url and "q=x+y" in url

    def test_keeps_explicit_scheme_and_strips_slashes(self):
        indexer = nzbsearch.Indexer("x", "http://box.local/", "/rss/", "K")
        assert indexer._build_url(t="caps") == "http://box.local/rss?t=caps"

    def test_drops_empty_params(self):
        indexer = nzbsearch.Indexer("x", "h.example", "/api", "K")
        url = indexer._build_url(t="search", cat=None, unused="", limit=50)
        assert "cat=" not in url and "unused=" not in url and "limit=50" in url


class TestParsing:

    def test_parse_results_fields(self, httpserver: HTTPServer):
        indexer = _make_indexer("a", httpserver)
        indexer.fetch = lambda **_: nzbsearch.parse_xml_response(_data("nzbsearch_results_a.xml"))
        results, total = indexer.search("Ubuntu")
        assert total == 2
        first = results[0]
        assert first.title == "Ubuntu.22.04.Desktop.amd64-ISO"
        assert first.url.endswith("aaa1.nzb&apikey=AKEY")
        assert first.baselink == "localhost"
        assert first.size_str
        assert isinstance(first.age, datetime)
        assert results[1].password == 1  # "password=1" in the RSS means protected
        assert [item.name for item in fields(nzbsearch.SearchResult)] == [
            "title",
            "url",
            "baselink",
            "size_str",
            "age",
            "category",
            "details_url",
            "password",
            "filegroup_id",
            "indexer",
            "kind",
            "size",
            "age_ts",
            "count_files",
            "has_nfo",
            "num_comments",
            "media_type",
            "erotic",
            "has_par2",
            "complete",
            "result_id",
        ]

    def test_newznab_error_message(self):
        with pytest.raises(nzbsearch.IndexerError) as exc:
            nzbsearch.parse_xml_response(b'<error code="100" description="Incorrect user credentials"/>')
        assert str(exc.value) == "Incorrect user credentials"

        # A normal RSS body must pass through untouched
        nzbsearch.parse_xml_response(b"<rss><channel></channel></rss>")

    def test_missing_item_date_defaults_to_zero_days(self):
        indexer = nzbsearch.Indexer("x", "example.com", "api", "KEY")
        indexer.fetch = lambda **_: ET.fromstring(
            "<rss><channel><item><link>https://example.com/item.nzb</link></item></channel></rss>"
        )
        results, _ = indexer.search("item")
        assert results[0].age == datetime(1970, 1, 1, tzinfo=timezone.utc)

    @pytest.mark.parametrize(
        ("details_url", "expected"),
        [
            ("https://example.com/details", "https://example.com/details"),
            ("http://example.com/details", "http://example.com/details"),
            ("javascript:alert(1)", ""),
            ("data:text/html,unsafe", ""),
            ("mailto:unsafe@example.com", ""),
            ("//example.com/details", ""),
        ],
    )
    def test_search_rejects_unsafe_details_url(self, details_url, expected):
        indexer = nzbsearch.Indexer("x", "example.com", "api", "KEY")
        indexer.fetch = lambda **_: ET.fromstring(
            f"<rss><channel><item><link>https://example.com/item.nzb</link>"
            f"<comments>{details_url}</comments></item></channel></rss>"
        )

        results, _ = indexer.search("item")

        assert results[0].details_url == expected


class TestNzbIndexerSearch:
    def test_adding_disabled_indexer_stays_disabled(self, monkeypatch):
        request = Mock()
        request.state.params = QueryParams({"name": "example", "host": "api.example.test", "api_key": "KEY"})
        monkeypatch.setattr(config, "save_config", lambda: None)
        monkeypatch.setattr(nzbsearch, "invalidate_categories", lambda: None)

        interface.config_nzbsearch_add_indexer(request)

        assert not config.get_config("indexers", "example").enable()

    def test_adding_indexer_with_colliding_domain_uses_distinct_names(self, monkeypatch):
        # Two indexers can share a root domain (two local instances, or accounts on
        # both api.x.com and x.com) - the explicit name, not the host, is the identifier
        monkeypatch.setattr(config, "save_config", lambda: None)
        monkeypatch.setattr(nzbsearch, "invalidate_categories", lambda: None)

        request_one = Mock()
        request_one.state.params = QueryParams({"name": "local-a", "host": "http://192.168.1.5:8080", "api_key": "KEY"})
        interface.config_nzbsearch_add_indexer(request_one)

        request_two = Mock()
        request_two.state.params = QueryParams({"name": "local-b", "host": "http://192.168.1.5:9090", "api_key": "KEY"})
        interface.config_nzbsearch_add_indexer(request_two)

        assert config.get_config("indexers", "local-a").host() == "http://192.168.1.5:8080"
        assert config.get_config("indexers", "local-b").host() == "http://192.168.1.5:9090"

    def test_saving_indexer_with_new_name_renames_it(self, monkeypatch):
        config.ConfigIndexer("example", {"host": "example.test", "api_key": "KEY", "enable": True})
        request = Mock()
        request.state.params = QueryParams(
            {"indexer": "example", "name": "renamed", "host": "example.test", "api_key": "KEY", "enable": "1"}
        )
        monkeypatch.setattr(config, "save_config", lambda: None)
        monkeypatch.setattr(nzbsearch, "invalidate_categories", lambda: None)

        interface.config_nzbsearch_save_indexer(request)

        assert config.get_config("indexers", "example") is None
        assert config.get_config("indexers", "renamed").host() == "example.test"

    def test_saving_indexer_with_colliding_new_name_keeps_old_name(self, monkeypatch):
        config.ConfigIndexer("alpha", {"host": "alpha.test", "api_key": "KEY", "enable": True})
        config.ConfigIndexer("beta", {"host": "beta.test", "api_key": "KEY", "enable": True})
        request = Mock()
        request.state.params = QueryParams(
            {"indexer": "alpha", "name": "beta", "host": "alpha.test", "api_key": "KEY", "enable": "1"}
        )
        monkeypatch.setattr(config, "save_config", lambda: None)
        monkeypatch.setattr(nzbsearch, "invalidate_categories", lambda: None)

        interface.config_nzbsearch_save_indexer(request)

        assert config.get_config("indexers", "alpha").host() == "alpha.test"
        assert config.get_config("indexers", "beta").host() == "beta.test"

    def test_toggling_indexer_updates_its_enabled_state(self, monkeypatch):
        config.ConfigIndexer("example", {"host": "example.test", "api_key": "KEY", "enable": True})
        request = Mock()
        request.state.params = QueryParams({"name": "example"})
        invalidate_categories = Mock()
        monkeypatch.setattr(config, "save_config", lambda: None)
        monkeypatch.setattr(nzbsearch, "invalidate_categories", invalidate_categories)

        interface.config_nzbsearch_toggle_indexer(request)

        assert not config.get_config("indexers", "example").enable()
        invalidate_categories.assert_called_once_with()

    def test_api_indexer_update_clears_category_cache(self, monkeypatch):
        config.ConfigIndexer("example", {"host": "example.test", "api_key": "KEY"})
        invalidate_categories = Mock()
        monkeypatch.setattr(nzbsearch, "invalidate_categories", invalidate_categories)

        api.handle_indexer_api(QueryParams({"name": "example", "host": "updated.example.test"}))

        invalidate_categories.assert_called_once_with()

    def test_config_indexer_save_clears_category_cache(self, monkeypatch):
        config.ConfigIndexer("example", {"host": "example.test", "api_key": "KEY"})
        request = Mock()
        request.state.params = QueryParams(
            {"indexer": "example", "name": "example", "host": "updated.example.test", "api_key": "KEY"}
        )
        invalidate_categories = Mock()
        monkeypatch.setattr(config, "save_config", lambda: None)
        monkeypatch.setattr(nzbsearch, "invalidate_categories", invalidate_categories)

        interface.config_nzbsearch_save_indexer(request)

        invalidate_categories.assert_called_once_with()

    def test_config_api_tests_indexer_with_json_result(self, monkeypatch):
        config.ConfigIndexer("example", {"host": "example.test", "api_key": "SECRET"})
        tested = {}

        def test(indexer):
            tested["api_key"] = indexer.api_key

        monkeypatch.setattr(nzbsearch.Indexer, "test", test)
        response = run_async(
            api.api_handler(
                QueryParams(
                    {
                        "mode": "config",
                        "name": "test_indexer",
                        "indexer": "example",
                        "host": "example.test",
                        "api_key": "******",
                        "output": "json",
                    }
                )
            )
        )
        assert json.loads(response.body)["value"] == {"result": True, "message": "Connected"}
        assert tested["api_key"] == "SECRET"

    def test_fan_out_combines_all_indexers_without_deduping(self, httpserver: HTTPServer):
        _route(httpserver, "/one", "nzbsearch_results_a.xml")
        _route(httpserver, "/two", "nzbsearch_results_b.xml")
        _make_indexer_config("alpha", httpserver, mount="/one")
        _make_indexer_config("beta", httpserver, mount="/two")

        results, _, _ = run_async(nzbsearch.NzbIndexerSearch().search("show"))
        assert len(results) == 4
        titles = [r.title for r in results]
        # The same release appears on both indexers; both copies are kept
        assert titles.count("Some.Show.S01E01.1080p.WEB.H264-GRP") == 2

    def test_auth_failure_does_not_break_other_indexers(self, httpserver: HTTPServer):
        _route(httpserver, "/ok", "nzbsearch_results_a.xml")
        httpserver.expect_request("/bad/api").respond_with_data(
            '<error code="100" description="Incorrect user credentials"/>', status=200
        )
        _make_indexer_config("good", httpserver, mount="/ok")
        _make_indexer_config("broken", httpserver, mount="/bad")

        results, _, _ = run_async(nzbsearch.NzbIndexerSearch().search("show"))
        assert len(results) == 2  # only the reachable indexer's results

    def test_failed_search_is_logged_as_warning(self, httpserver: HTTPServer, caplog):
        httpserver.expect_request("/bad/api").respond_with_data("Forbidden", status=403)
        _make_indexer_config("broken", httpserver, mount="/bad")

        with caplog.at_level("WARNING"):
            run_async(nzbsearch.NzbIndexerSearch().search("show"))
        assert any(
            "broken" in r.message and "HTTP 403" in r.message for r in caplog.records if r.levelname == "WARNING"
        )

    def test_indexer_test_rejects_bad_key_when_caps_is_public(self, httpserver: HTTPServer):
        def handler(request):
            if request.args.get("t") == "caps":
                return Response(_data("nzbsearch_results_a.xml"), content_type="application/rss+xml")
            return Response('<error code="100" description="Incorrect user credentials"/>')

        httpserver.expect_request("/pub/api").respond_with_handler(handler)
        indexer = _make_indexer("pub", httpserver)
        indexer.api_url = httpserver.url_for("/pub/api")
        with pytest.raises(nzbsearch.IndexerError, match="Incorrect user credentials"):
            indexer.test()

    def test_no_indexers_configured(self):
        results, total_available, indexer_status = run_async(nzbsearch.NzbIndexerSearch().search("show"))
        assert results == []
        assert total_available == 0
        assert indexer_status == []

    def test_empty_query_skips_newznab_indexers(self):
        # "Gerade beliebt" is the Atimto discover list (concept A1): a
        # Newznab-only setup has no discover list and answers empty
        searcher = nzbsearch.NzbIndexerSearch()
        searcher.indexers = [nzbsearch.Indexer("nn", "http://nn.example", "/api", "K")]
        results, total_available, indexer_status = run_async(searcher.search(""))
        assert results == []
        assert total_available == 0
        assert indexer_status == []

    def test_category_filter_and_fixed_limit_passed_through(self, httpserver: HTTPServer):
        seen = {}

        def handler(request):
            seen["cat"] = request.args.get("cat")
            seen["offset"] = request.args.get("offset")
            seen["limit"] = request.args.get("limit")
            return Response(_data("nzbsearch_results_a.xml"), content_type="application/rss+xml")

        httpserver.expect_request("/x/api").respond_with_handler(handler)
        _make_indexer_config("x", httpserver, mount="/x")
        run_async(nzbsearch.NzbIndexerSearch().search("show", category_ids=[2000, 2040]))
        assert seen == {"cat": "2000,2040", "offset": None, "limit": "100"}


class TestCategories:
    def test_category_tree_uses_indexer_caps(self, httpserver: HTTPServer):
        nzbsearch.invalidate_categories()
        _route(httpserver, "/one", "nzbsearch_results_a.xml")
        httpserver.expect_request("/two/api").respond_with_data(
            """
            <caps><categories>
                <category id="1000"><subcat id="1010" name="NDS"/></category>
                <category id="2000"><subcat id="2010" name="Foreign"/></category>
            </categories></caps>
            """,
            content_type="application/xml",
        )
        _make_indexer_config("alpha", httpserver, mount="/one")
        _make_indexer_config("beta", httpserver, mount="/two")
        tree = run_async(nzbsearch.NzbIndexerSearch().category_tree())
        assert [category["id"] for category in tree] == list(range(1000, 9000, 1000))
        assert tree[0]["subcats"] == [{"id": 1010, "name": "NDS"}]
        assert tree[1]["subcats"] == [
            {"id": 2010, "name": "Foreign"},
            {"id": 2030, "name": "SD"},
            {"id": 2040, "name": "HD"},
            {"id": 2045, "name": "UHD"},
        ]
        assert tree[4]["subcats"] == [
            {"id": 5030, "name": "SD"},
            {"id": 5040, "name": "HD"},
            {"id": 5070, "name": "Anime"},
        ]

    def test_category_tree_caches_caps_until_invalidated(self):
        calls = 0
        indexer = nzbsearch.Indexer("x", "example.com", "api", "KEY")

        def get_categories():
            nonlocal calls
            calls += 1
            return [ET.fromstring('<category id="2000"><subcat id="2040" name="HD"/></category>')]

        searcher = nzbsearch.NzbIndexerSearch()
        searcher.indexers = [indexer]
        indexer.get_categories = get_categories
        nzbsearch.invalidate_categories()

        assert run_async(searcher.category_tree())[1]["subcats"] == [{"id": 2040, "name": "HD"}]
        assert run_async(searcher.category_tree())[1]["subcats"] == [{"id": 2040, "name": "HD"}]
        assert calls == 1

        nzbsearch.invalidate_categories()
        assert run_async(searcher.category_tree())[1]["subcats"] == [{"id": 2040, "name": "HD"}]
        assert calls == 2
        nzbsearch.invalidate_categories()


# --------------------------------------------------------------------------- #
#  sabnzbd.atimto - the UseNeXT / Tangysoft binary RPC indexer
# --------------------------------------------------------------------------- #
def _capture_plain() -> bytes:
    """Tangysoft capture A1: hello + a "test" call carrying one String arg."""
    stream = atimto.AtimtoStream(None)
    stream.hello()
    stream.call("test")
    stream.string("hello world")
    return bytes(stream._out)


class TestAtimtoCodec:
    def test_hello_and_call_plaintext_matches_capture(self):
        assert _capture_plain() == bytes.fromhex(
            "00000005"
            "000000ff"
            "0003"
            "00000000"
            "00000000"
            "00000000"
            "00000001"
            "00000004"
            "74657374"
            "0000005b"
            "00000000"
            "00000007"
            "00570069006e0064006f00770073"
            "01"
            "00000001"
            "00000000"
            "0000000b"
            "00680065006c006c006f00200077006f0072006c0064"
        )

    def test_scramble_matches_capture_wire(self):
        # The Tangysoft capture (proto52/57, "WB(97)"): the first wire block
        # leaves the client as ff 01 + the scrambled hello/test call above
        assert atimto.Keystream().scramble(_capture_plain()) == bytes.fromhex(
            "ff01a8d75ce9ce8054ad65db209be2042f2a5e51"
            "f44ea8d75cf1ce81545165df54fe91702f2a5e0a"
            "f44ea8d75cf1ce86540665b6946e551c2f455edb"
            "f43da9d75cf1cf8854a86548946e5edc47993b23"
            "98c1c5d733f1ef8823a80a48e66e0cdcf3"
        )

    def test_keystream_table_evolution(self):
        # The table persists for the whole connection: the same plaintext must
        # not produce the same wire bytes twice, and a fresh connection must
        # reproduce the first block exactly
        ks = atimto.Keystream()
        first = ks.scramble(b"get_publickey")
        second = ks.scramble(b"get_publickey")
        assert first[2:] != second[2:]
        assert atimto.Keystream().scramble(b"get_publickey") == first


class _FakeSocket:
    """Socket double: delivers the wire bytes in one piece, then EOF."""

    def __init__(self, data: bytes):
        self._data = data
        self._pos = 0
        self._timeout = None

    def recv(self, count: int) -> bytes:
        chunk = self._data[self._pos : self._pos + count]
        self._pos += count
        return chunk

    def settimeout(self, timeout):
        self._timeout = timeout

    def gettimeout(self):
        return self._timeout


def _loaded_stream(wire: bytes) -> atimto.AtimtoStream:
    """A stream pre-loaded with wire bytes; any further read hits EOF."""
    return atimto.AtimtoStream(_FakeSocket(wire))


def _gzip_member(payload: bytes) -> bytes:
    compressor = zlib.compressobj(zlib.Z_DEFAULT_COMPRESSION, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    return compressor.compress(payload) + compressor.flush()


class TestAtimtoStream:
    def test_read_response_plain_frame(self):
        wire = struct.pack(">Hi", atimto.RESULT_ID, 3) + b"abc"
        assert _loaded_stream(wire).read_response() == (atimto.RESULT_ID, b"abc")

    def test_read_response_gzip_frame_ignores_trailing_bytes(self):
        # The server may hang up right after the answer; trailing bytes past
        # the gzip member must not break parsing of the frame itself
        stream = _loaded_stream(_gzip_member(struct.pack(">Hi", 0, 4) + b"oops") + b"TAIL")
        assert stream.read_response() == (0, b"oops")

    def test_read_response_rejects_implausible_length(self):
        # A foreign protocol (e.g. plain HTTP) must not block on a huge length
        with pytest.raises(atimto.AtimtoError):
            _loaded_stream(struct.pack(">Hi", atimto.RESULT_ID, atimto.MAX_RESPONSE_SIZE + 1)).read_response()
        with pytest.raises(atimto.AtimtoError):
            _loaded_stream(struct.pack(">Hi", atimto.RESULT_ID, -5)).read_response()

    def test_read_response_rejects_truncated_and_corrupt_frames(self):
        truncated = _gzip_member(struct.pack(">Hi", atimto.RESULT_ID, 100) + b"short")
        with pytest.raises(atimto.AtimtoError):
            _loaded_stream(truncated).read_response()
        with pytest.raises(atimto.AtimtoError):
            _loaded_stream(b"\x1f\x8b" + b"not even deflate").read_response()

    def test_read_response_bounds_gzip_output(self):
        # A huge or lying length must not expand without bound before the
        # binsearch fallback runs
        bomb = _gzip_member(struct.pack(">Hi", atimto.RESULT_ID, atimto.MAX_RESPONSE_SIZE + 1))
        with pytest.raises(atimto.AtimtoError):
            _loaded_stream(bomb).read_response()
        lying = _gzip_member(struct.pack(">Hi", atimto.RESULT_ID, 3) + b"abcdefghij")
        with pytest.raises(atimto.AtimtoError):
            _loaded_stream(lying).read_response()


def _filegroup(filegroup_id: int, title: str, newsgroup: str, size: int = 1000) -> dict:
    """A complete Filegroup record for the indexer tests."""
    return {
        "filegroup_id": filegroup_id,
        "title": title,
        "size": size,
        "count_files": 1,
        "last_date": datetime(2026, 12, 1, tzinfo=timezone.utc),
        "newsgroup": newsgroup,
        "is_index": False,
        "is_nfo": False,
        "thread_type": 1028,
        "num_comments": 0,
        "avg_rating": 0,
        "flags": 0,
    }


def _never_binsearch(monkeypatch):
    """Make any binsearch detour fail loudly."""
    monkeypatch.setattr(atimto.requests, "get", lambda *args, **kwargs: pytest.fail("binsearch must not be queried"))


class TestAtimtoIndexer:
    def test_host_parsing(self):
        indexer = atimto.AtimtoIndexer("x", "search.usenext.de:8443")
        assert indexer.host == "search.usenext.de"
        assert indexer.port == 8443

        indexer = atimto.AtimtoIndexer("x", "https://search.usenext.de")
        assert indexer.host == "search.usenext.de"
        assert indexer.port == atimto.DEFAULT_PORT

        indexer = atimto.AtimtoIndexer("x")
        assert indexer.host == atimto.DEFAULT_HOST
        assert indexer.port == atimto.DEFAULT_PORT

    def test_rpc_search_returns_filegroups(self, monkeypatch):
        # The RPC path is primary: filegroups become SearchResults with the
        # filegroup id and media heuristics - no binsearch detour
        class OkClient:
            def __init__(self, host, port=None, app_vers=""):
                pass

            def search_filegroups(self, query, category="", more_results=False, language="en-US", is_generated=False):
                return False, [_filegroup(12345, "Ubuntu.24.04.Desktop.amd64.iso", "alt.binaries.linux.iso")]

            def close(self):
                pass

        monkeypatch.setattr(atimto, "AtimtoClient", OkClient)
        _never_binsearch(monkeypatch)

        results, total = atimto.AtimtoIndexer("x", "search.usenext.de").search("ubuntu")
        assert total == 1
        first = results[0]
        assert first.filegroup_id == 12345
        assert first.kind == "atimto"
        assert first.indexer == ""  # the fan-out stamps it, the indexer does not
        assert first.media_type == "software"
        assert first.url == ""
        assert first.result_id == "12345"
        assert first.age_ts > 0

    def test_rpc_search_reports_the_cap(self, monkeypatch):
        class CappedClient:
            def __init__(self, host, port=None, app_vers=""):
                pass

            def search_filegroups(self, *args, **kwargs):
                return True, []  # is_more: the server has more than it sent

            def close(self):
                pass

        monkeypatch.setattr(atimto, "AtimtoClient", CappedClient)
        indexer = atimto.AtimtoIndexer("x")
        results, total = indexer.search("ubuntu")
        assert indexer.capped is True
        assert results == [] and total is None

    def test_binsearch_fallback_when_rpc_rejects(self, monkeypatch):
        class RejectingClient:
            def __init__(self, host, port=None, app_vers=""):
                pass

            def search_filegroups(self, *args, **kwargs):
                raise atimto.AtimtoError("4- Client is too old.")

            def close(self):
                pass

        monkeypatch.setattr(atimto, "AtimtoClient", RejectingClient)

        seen = {}

        def fake_get(url, **kwargs):
            seen["url"] = url
            response = Mock()
            response.text = _data("nzbsearch_binsearch.html").decode("utf-8")
            response.raise_for_status = lambda: None
            return response

        monkeypatch.setattr(atimto.requests, "get", fake_get)

        indexer = atimto.AtimtoIndexer("x", "search.usenext.de")
        results, total = indexer.search("ubuntu")
        assert indexer.fallback is True
        assert "q=ubuntu" in seen["url"]
        assert results
        assert total == len(results)
        first = results[0]
        assert "ubuntu.bold.ttf" in first.title
        assert first.url == "https://binsearch.info/nzb?id=NWZiNTYzNTAtMTY3Zi0zNGYxLWExNDEtZTYzMDExYzA1YzYz"
        assert first.baselink == "binsearch.info"
        assert first.size_str == "336 KB"  # normalized to SABnzbd's unit style
        assert first.category == "alt.binaries.cores"
        assert timedelta(days=6) < datetime.now(timezone.utc) - first.age < timedelta(days=8)
        assert first.details_url == "https://binsearch.info/details/NWZiNTYzNTAtMTY3Zi0zNGYxLWExNDEtZTYzMDExYzA1YzYz"

    @pytest.mark.parametrize(
        ("group", "title", "expected"),
        [
            ("alt.binaries.mp3", "Some.Album.2024", "audio"),
            ("alt.binaries.tv", "Show.S01E02.720p", "video"),
            ("alt.binaries.e-book", "A.Book.Title", "books"),
            ("alt.binaries.xbox", "Game.NSP", "games"),
            ("alt.binaries.pictures.celebrities", "Holiday.Set", "images"),
            ("alt.binaries.pc.games", "Installer", "games"),  # games beats software
            ("alt.binaries.soft.windows", "Tool.1.0", "software"),
            ("alt.binaries.multimedia", "Whatever", "other"),  # unknown stays visible
        ],
    )
    def test_media_type_heuristics(self, group, title, expected):
        assert atimto.media_type_of(group, title) == expected

    def test_erotic_flag(self):
        assert atimto.is_erotic("alt.binaries.xxx", "Set") is True
        assert atimto.is_erotic("alt.binaries.pictures", "Holiday") is False

    def test_password_hints_from_nfo_and_comments(self, monkeypatch):
        class HintClient:
            def __init__(self, host, port=None, app_vers=""):
                pass

            def get_nfo(self, thread_id):
                return True, b"Password: sekret123\r\nEnjoy!\r\n"

            def get_comments(self, thread_id):
                return [
                    {"author": "a", "text": "pw = second456", "lang": "en", "rating": 0, "created": None},
                    {"author": "b", "text": "Passt super, wirklich", "lang": "de", "rating": 0, "created": None},
                ]

            def close(self):
                pass

        monkeypatch.setattr(atimto, "AtimtoClient", HintClient)
        candidates = atimto.AtimtoIndexer("x").password_candidates(7)
        # "Passt super" has no separator and must not yield a hint
        assert [(c["password"], c["source"]) for c in candidates] == [
            ("sekret123", "nfo"),
            ("second456", "comment"),
        ]

    def test_build_nzb_filters_segmentless_files(self, monkeypatch):
        class NzbClient:
            def __init__(self, host, port=None, app_vers=""):
                pass

            def get_thread_files(self, thread_id):
                filegroup = _filegroup(thread_id, "Release.Title", "alt.binaries.test")
                articles = [
                    {
                        "file_id": 1,
                        "subject": "a.bin",
                        "author": "poster",
                        "size": 50,
                        "date": datetime(2026, 1, 1, tzinfo=timezone.utc),
                        "total_parts": 1,
                        "message_id": "<m1@x>",
                        "newsgroup": "alt.binaries.test",
                        "thread_id": thread_id,
                        "complete": True,
                        "is_upload_file": True,
                    },
                    {
                        "file_id": 2,
                        "subject": "b.bin",
                        "author": "poster",
                        "size": 50,
                        "date": datetime(2026, 1, 1, tzinfo=timezone.utc),
                        "total_parts": 0,
                        "message_id": "",
                        "newsgroup": "alt.binaries.test",
                        "thread_id": thread_id,
                        "complete": True,
                        "is_upload_file": True,
                    },
                ]
                return filegroup, articles

            def get_parts_batch(self, file_ids):
                # Only file 1 has segments; file 2 would stall the queue empty
                assert file_ids == [1, 2]
                return {1: [{"part_num": 1, "size": 50, "message_id": "<m1@x>"}]}

            def close(self):
                pass

        monkeypatch.setattr(atimto, "AtimtoClient", NzbClient)
        nzb_content, nzb_filename = atimto.AtimtoIndexer("x").build_nzb(99)
        assert nzb_filename == "Release.Title.nzb"
        nzb = nzb_content.decode("utf-8")
        assert nzb.count("<file ") == 1
        assert 'subject="a.bin"' in nzb
        assert "b.bin" not in nzb
        assert '<segment bytes="50" number="1">m1@x</segment>' in nzb

    def test_build_nzb_with_file_selection(self, monkeypatch):
        # The detail area's file selection grabs only the chosen files
        class SelectionClient:
            def __init__(self, host, port=None, app_vers=""):
                pass

            def get_thread_files(self, thread_id):
                filegroup = _filegroup(thread_id, "Package.Title", "alt.binaries.test")
                articles = [
                    {
                        "file_id": file_id,
                        "subject": name,
                        "author": "poster",
                        "size": 10,
                        "date": datetime(2026, 1, 1, tzinfo=timezone.utc),
                        "total_parts": 1,
                        "message_id": f"<m{file_id}@x>",
                        "newsgroup": "alt.binaries.test",
                        "thread_id": thread_id,
                        "complete": True,
                        "is_upload_file": True,
                    }
                    for file_id, name in [(1, "a.bin"), (2, "b.bin"), (3, "c.bin")]
                ]
                return filegroup, articles

            def get_parts_batch(self, file_ids):
                return {file_id: [{"part_num": 1, "size": 10, "message_id": f"<m{file_id}@x>"}] for file_id in file_ids}

            def close(self):
                pass

        monkeypatch.setattr(atimto, "AtimtoClient", SelectionClient)
        nzb_content, _ = atimto.AtimtoIndexer("x").build_nzb(99, file_ids=[2, 3])
        nzb = nzb_content.decode("utf-8")
        assert nzb.count("<file ") == 2
        assert "a.bin" not in nzb
        assert 'subject="b.bin"' in nzb and 'subject="c.bin"' in nzb

    def test_parse_binsearch_rows_strips_cloudflare_email_markup(self):
        # Cloudflare rewrites e-mail addresses inside the subject link; the
        # markup must not leak into the title, escaped subject text must survive
        page = (
            '<tr><td class="break-keep"><a href="/details/QU9BRA==">Re: hi '
            '<span class="__cf_email__" data-cfemail="ab">[email protected]</span> &lt;TOWN&gt;</a></td></tr>'
        )
        row = atimto.parse_binsearch_rows(page)[0]
        assert row["subject"] == "Re: hi [email protected] <TOWN>"

    @pytest.mark.parametrize(
        ("text", "delta"),
        [("12 hours", timedelta(hours=12)), ("3 days", timedelta(days=3)), ("2 weeks", timedelta(weeks=2))],
    )
    def test_age_text_parsing(self, text, delta):
        age = atimto._parse_age_text(text)
        assert abs((datetime.now(timezone.utc) - age) - delta) < timedelta(seconds=5)

    def test_garbage_age_is_unknown(self):
        assert atimto._parse_age_text("whenever") == nzbsearch.UNKNOWN_AGE

    def test_empty_query_is_the_discover_search(self, monkeypatch):
        # "Gerade beliebt" (concept A1): an empty query asks the server for
        # its recent list instead of returning nothing
        class DiscoverClient:
            def __init__(self, host, port=None, app_vers=""):
                pass

            def search_filegroups(self, query):
                assert query == ""
                return False, [_filegroup(7, "Recent.Title", "alt.binaries.test")]

            def close(self):
                pass

        monkeypatch.setattr(atimto, "AtimtoClient", DiscoverClient)
        results, total = atimto.AtimtoIndexer("x").search("   ")
        assert total == 1
        assert len(results) == 1
        assert results[0].title == "Recent.Title"
        assert results[0].kind == "atimto"

    def test_empty_query_failure_has_no_fallback(self, monkeypatch):
        # Discover has no binsearch equivalent: a failure raises, so the UI
        # shows an error instead of an empty "successful" list
        class BrokenClient:
            def __init__(self, host, port=None, app_vers=""):
                pass

            def search_filegroups(self, query):
                raise atimto.AtimtoError("down")

            def close(self):
                pass

        monkeypatch.setattr(atimto, "AtimtoClient", BrokenClient)
        with pytest.raises(atimto.AtimtoError):
            atimto.AtimtoIndexer("x").search("")


class TestAtimtoConfig:
    def test_indexer_from_config_dispatches_on_kind(self):
        config.ConfigIndexer("nn", {"host": "api.example.test", "api_key": "K"})
        config.ConfigIndexer("at", {"host": "search.usenext.de", "kind": "atimto"})
        assert config.get_config("indexers", "nn").kind() == "newznab"  # the default
        assert isinstance(nzbsearch.indexer_from_config(config.get_config("indexers", "nn")), nzbsearch.Indexer)
        assert isinstance(nzbsearch.indexer_from_config(config.get_config("indexers", "at")), atimto.AtimtoIndexer)

    def test_adding_atimto_indexer_persists_kind(self, monkeypatch):
        request = Mock()
        request.state.params = QueryParams({"name": "usenext", "host": "search.usenext.de", "kind": "atimto"})
        monkeypatch.setattr(config, "save_config", lambda: None)
        monkeypatch.setattr(nzbsearch, "invalidate_categories", lambda: None)

        interface.config_nzbsearch_add_indexer(request)

        assert config.get_config("indexers", "usenext").kind() == "atimto"

    def test_api_test_indexer_uses_the_kind(self, monkeypatch):
        tested = {}

        def fake_test(self):
            tested["name"] = self.name
            tested["host"] = self.host

        monkeypatch.setattr(atimto.AtimtoIndexer, "test", fake_test)
        response = run_async(
            api.api_handler(
                QueryParams(
                    {
                        "mode": "config",
                        "name": "test_indexer",
                        "indexer": "at",
                        "host": "search.usenext.de",
                        "kind": "atimto",
                        "output": "json",
                    }
                )
            )
        )
        assert json.loads(response.body)["value"]["result"] is True
        assert tested == {"name": "at", "host": "search.usenext.de"}


class TestSavedSearchesApi:
    def test_saved_search_roundtrip(self):
        # save -> seen -> delete, each answering with the full list
        response = run_async(
            api.api_handler(
                QueryParams(
                    {
                        "mode": "nzbsearch",
                        "name": "save",
                        "title": "Linux",
                        "query": "linux",
                        "notify": "1",
                        "output": "json",
                    }
                )
            )
        )
        data = json.loads(response.body)["nzbsearch"]
        assert len(data) == 1
        assert data[0]["title"] == "Linux"
        assert data[0]["query"] == "linux"
        assert data[0]["notify"] is True

        response = run_async(
            api.api_handler(
                QueryParams({"mode": "nzbsearch", "name": "seen", "title": "Linux", "value": "1,2", "output": "json"})
            )
        )
        data = json.loads(response.body)["nzbsearch"]
        assert data[0]["seen"] == ["1", "2"]
        assert data[0]["last_check"] > 0

        response = run_async(
            api.api_handler(
                QueryParams({"mode": "nzbsearch", "name": "delete_saved", "title": "Linux", "output": "json"})
            )
        )
        assert json.loads(response.body)["nzbsearch"] == []
