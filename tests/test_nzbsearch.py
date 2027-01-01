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
tests.test_nzbsearch - Testing sabnzbd.nzbsearch
"""

import json
import os
import xml.etree.ElementTree as ET
from datetime import datetime, UTC

import pytest
import requests
from pytest_httpserver import HTTPServer
from starlette.datastructures import QueryParams
from werkzeug import Response

import sabnzbd.api as api
import sabnzbd.config as config
import sabnzbd.interface as interface
import sabnzbd.nzbsearch as nzbsearch
import sabnzbd.cfg as cfg
from tests.testhelper import SAB_DATA_DIR, mock_request, run_async


def _data(name: str) -> bytes:
    with open(os.path.join(SAB_DATA_DIR, name), "rb") as f:
        return f.read()


def _make_indexer_config(
    name: str, httpserver: HTTPServer, mount: str = "", enable: bool = True
) -> config.ConfigIndexer:
    return config.ConfigIndexer(
        name,
        {
            "host": httpserver.url_for(mount).rstrip("/"),
            "api_path": "/api",
            "api_key": "KEY",
            "enable": enable,
        },
    )


def _route(httpserver: HTTPServer, mount: str, results_file: str, total: int = 2):
    """Answer t=caps and t=search for one mounted indexer path"""
    results = _data(results_file).replace(b'total="2"', b'total="%d"' % total)

    def handler(request):
        function = request.args.get("t")
        if function == "caps":
            return Response(_data("nzbsearch_caps.xml"), content_type="application/xml")
        if function == "search":
            return Response(results, content_type="application/rss+xml")
        return Response("<error code='202' description='No such function'/>", status=200)

    httpserver.expect_request(mount + "/api").respond_with_handler(handler)


class TestUrlBuilder:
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

    def test_parse_results(self):
        indexer = nzbsearch.Indexer("a", "https://api.example.com", "/api", "KEY")
        indexer.fetch = lambda **_: nzbsearch.parse_xml_response(_data("nzbsearch_results_a.xml"))
        results, total = indexer.search("Ubuntu")
        assert total == 2
        assert results == [
            nzbsearch.SearchResult(
                title="Ubuntu.22.04.Desktop.amd64-ISO",
                url="https://a.example.com/getnzb/aaa1.nzb&apikey=AKEY",
                baselink="example.com",
                size_str="2.8 GB",
                age=datetime(2024, 9, 2, 11, 30, tzinfo=UTC),
                category="PC > ISO",
                details_url="https://a.example.com/details/aaa1#comments",
                password=False,
            ),
            nzbsearch.SearchResult(
                title="Some.Show.S01E01.1080p.WEB.H264-GRP",
                url="https://a.example.com/getnzb/aaa2.nzb&apikey=AKEY",
                baselink="example.com",
                size_str="762.9 MB",
                age=datetime(2024, 9, 3, 8, 45, tzinfo=UTC),
                category="TV > HD",
                details_url="",
                password=True,
            ),
        ]

    def test_newznab_error_message(self):
        with pytest.raises(nzbsearch.IndexerError) as exc:
            nzbsearch.parse_xml_response(b'<error code="100" description="Incorrect user credentials"/>')
        assert str(exc.value) == "Incorrect user credentials"
        assert exc.value.code == 100

        # Unknown and unsupported encodings do not raise a regular ParseError
        for encoding in (b"unknown", b"utf-32"):
            with pytest.raises(nzbsearch.IndexerError, match="Invalid indexer response"):
                nzbsearch.parse_xml_response(b'<?xml version="1.0" encoding="%s"?><error code="100"/>' % encoding)

        # A normal RSS body must pass through untouched
        nzbsearch.parse_xml_response(b"<rss><channel></channel></rss>")

    def test_missing_or_invalid_item_date(self):
        indexer = nzbsearch.Indexer("x", "example.com", "api", "KEY")
        # The last one is after the year 9999 in UTC
        for date in ("", "invalid", "Fri, 31 Dec 9999 23:59:59 -0100"):
            indexer.fetch = lambda **_: ET.fromstring(
                "<rss><channel><item><link>https://example.com/item.nzb</link>"
                f"<pubDate>{date}</pubDate></item></channel></rss>"
            )
            results, _ = indexer.search("item")
            assert results[0].age == datetime(1970, 1, 1, tzinfo=UTC), date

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


class TestIndexerConfig:
    @pytest.fixture(autouse=True)
    def no_config_file(self, monkeypatch):
        monkeypatch.setattr(config, "save_config", lambda: None)

    @staticmethod
    def post(handler, **params):
        handler(mock_request(method="POST", params=QueryParams(params)))

    def test_add_indexers(self):
        # Multiple indexers can be on the same server, and without the switch they are disabled
        for name, port, switch in (("local-a", 8080, {}), ("local-b", 9090, {"enable": "1"})):
            host = f"http://192.168.1.5:{port}"
            self.post(interface.config_nzbsearch_add_indexer, name=name, host=host, api_key="KEY", **switch)
        assert [(name, indexer.host(), indexer.enable()) for name, indexer in config.get_indexers().items()] == [
            ("local-a", "http://192.168.1.5:8080", False),
            ("local-b", "http://192.168.1.5:9090", True),
        ]

    def test_rename_indexer(self):
        """The old name is kept if the new name is already used"""
        for name in ("alpha", "beta"):
            config.ConfigIndexer(name, {"host": f"{name}.test", "api_key": "KEY"})
        for new_name, names in (("beta", {"alpha", "beta"}), ("renamed", {"renamed", "beta"})):
            self.post(interface.config_nzbsearch_save_indexer, indexer="alpha", name=new_name, host="alpha.test")
            assert set(config.get_indexers()) == names
            assert config.get_config("indexers", "beta").host() == "beta.test"
        assert config.get_config("indexers", "renamed").host() == "alpha.test"

    def test_changes_clear_category_cache(self):
        config.ConfigIndexer("example", {"host": "example.test", "api_key": "KEY", "enable": True})
        for change, params in (
            (interface.config_nzbsearch_toggle_indexer, {"name": "example"}),
            (interface.config_nzbsearch_save_indexer, {"indexer": "example", "name": "example", "host": "new.test"}),
            (interface.config_nzbsearch_add_indexer, {"name": "other", "host": "other.test"}),
            (interface.config_nzbsearch_del_indexer, {"indexer": "other"}),
        ):
            nzbsearch.CATEGORY_CACHE.set([])
            self.post(change, **params)
            assert nzbsearch.CATEGORY_CACHE.get() is None, change

        nzbsearch.CATEGORY_CACHE.set([])
        api.handle_indexer_api(QueryParams({"name": "example", "host": "updated.test"}))
        assert nzbsearch.CATEGORY_CACHE.get() is None
        assert config.get_config("indexers", "example").host() == "updated.test"

    def test_toggle_indexer(self):
        config.ConfigIndexer("example", {"host": "example.test", "api_key": "KEY", "enable": True})
        for enabled in (False, True):
            self.post(interface.config_nzbsearch_toggle_indexer, name="example")
            assert config.get_config("indexers", "example").enable() == enabled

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


class TestNzbIndexerSearch:
    def test_combine_enabled_indexers(self, httpserver: HTTPServer):
        _route(httpserver, "/one", "nzbsearch_results_a.xml")
        _route(httpserver, "/two", "nzbsearch_results_b.xml", total=250)
        _make_indexer_config("alpha", httpserver, mount="/one")
        _make_indexer_config("beta", httpserver, mount="/two")
        _make_indexer_config("disabled", httpserver, mount="/two", enable=False)

        results, total = run_async(nzbsearch.NzbIndexerSearch().search("show"))
        # Newest first, a release that is on both indexers is kept twice
        assert [(result.title, result.url.partition("&")[0]) for result in results] == [
            ("Another.Movie.2021.1080p.BluRay.x264-GRP", "https://b.example.com/getnzb/bbb2.nzb"),
            ("Some.Show.S01E01.1080p.WEB.H264-GRP", "https://b.example.com/getnzb/bbb1.nzb"),
            ("Some.Show.S01E01.1080p.WEB.H264-GRP", "https://a.example.com/getnzb/aaa2.nzb"),
            ("Ubuntu.22.04.Desktop.amd64-ISO", "https://a.example.com/getnzb/aaa1.nzb"),
        ]
        assert total == 252

    def test_failures_do_not_break_other_indexers(self, httpserver: HTTPServer, monkeypatch):
        _route(httpserver, "/ok", "nzbsearch_results_a.xml")
        httpserver.expect_request("/bad/api").respond_with_data(
            '<error code="100" description="Incorrect user credentials"/>', status=200
        )
        _make_indexer_config("good", httpserver, mount="/ok")
        _make_indexer_config("broken", httpserver, mount="/bad")
        _make_indexer_config("crash", httpserver, mount="/ok")
        real_search = nzbsearch.Indexer.search

        def search(indexer, *args):
            if indexer.name == "crash":
                raise ValueError("Unexpected")
            return real_search(indexer, *args)

        monkeypatch.setattr(nzbsearch.Indexer, "search", search)

        results, _ = run_async(nzbsearch.NzbIndexerSearch().search("show"))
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
        indexer = nzbsearch.indexer_from_config(_make_indexer_config("pub", httpserver, mount="/pub"))
        with pytest.raises(nzbsearch.IndexerError, match="Incorrect user credentials"):
            indexer.test()

    def test_https_verification(self, mocker):
        get = mocker.patch("requests.get", side_effect=requests.ConnectionError("No route"))
        for enabled in (True, False):
            cfg.enable_https_verification.set(enabled)
            with pytest.raises(nzbsearch.IndexerError, match="Cannot reach indexer: No route"):
                nzbsearch.Indexer("x", "example.com", "api", "KEY").test()
            # As a number it would be used as a path
            assert get.call_args.kwargs["verify"] is enabled

    def test_no_indexers_configured(self):
        results, total_available = run_async(nzbsearch.NzbIndexerSearch().search("show"))
        assert results == []
        assert total_available == 0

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
    @pytest.fixture(autouse=True)
    def clear_cache(self):
        nzbsearch.invalidate_categories()
        yield
        nzbsearch.invalidate_categories()

    def test_category_tree_uses_indexer_caps(self, httpserver: HTTPServer):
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
        # Should not hold up the others
        httpserver.expect_request("/bad/api").respond_with_data(status=500)
        _make_indexer_config("broken", httpserver, mount="/bad")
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

    def test_category_tree_caches_caps_until_invalidated(self, httpserver: HTTPServer):
        _make_indexer_config("x", httpserver, mount="/x")
        httpserver.expect_oneshot_request("/x/api").respond_with_data(status=500)
        _route(httpserver, "/x", "nzbsearch_results_a.xml")

        # Failures are not cached
        movies = [{"id": 2030, "name": "SD"}, {"id": 2040, "name": "HD"}, {"id": 2045, "name": "UHD"}]
        for invalidate, requests_sent, subcats in (
            (False, 1, []),
            (False, 2, movies),
            (False, 2, movies),
            (True, 3, movies),
        ):
            if invalidate:
                nzbsearch.invalidate_categories()
            tree = run_async(nzbsearch.NzbIndexerSearch().category_tree())
            assert tree[1]["subcats"] == subcats
            assert len(httpserver.log) == requests_sent
