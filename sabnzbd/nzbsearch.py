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

"""sabnzbd.nzbsearch - Search configured indexers.

Two indexer implementations:
    Indexer          - one configured Newznab endpoint (this module).
    AtimtoIndexer    - one UseNeXT Atimto endpoint (sabnzbd.atimto).
NzbIndexerSearch fans a search out across configured indexers.

This module only returns plain dataclasses/lists/dicts - building the actual
API response belongs to api.py.
"""

from __future__ import annotations

import asyncio
import logging
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from threading import Lock

import requests
from starlette.concurrency import run_in_threadpool

import sabnzbd
import sabnzbd.config as config
from sabnzbd.decorators import synchronized
from sabnzbd.misc import get_base_url, int_conv, to_units

SEARCH_LIMIT = 100  # latest results requested per indexer
DEFAULT_TIMEOUT = 15  # seconds per indexer request; not user-configurable
UNKNOWN_AGE = datetime(1970, 1, 1, tzinfo=timezone.utc)


class IndexerError(Exception):
    """A single indexer request failed."""


def text_from_element(element: ET.Element, tag: str) -> str:
    return (element.findtext(tag) or "").strip()


def valid_details_url(url: str) -> str:
    try:
        return url if urllib.parse.urlparse(url).scheme.lower() in ("http", "https") else ""
    except ValueError:
        return ""


def parse_xml_response(data: bytes) -> ET.Element:
    """Parse an indexer XML response and raise its reported error, if any."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as error:
        raise IndexerError(f"Invalid indexer response: {error}")
    if root.tag.lower().endswith("error"):
        raise IndexerError(root.get("description") or "Unknown indexer error")
    return root


@dataclass(slots=True)
class SearchResult:
    """One search hit, normalized for the search UI.

    The fields mirror what the indexers actually report (File-First concept,
    decision 4): anything an indexer cannot know stays None/0 instead of
    pretending. ``filegroup_id`` marks Atimto rows - they carry the release
    detail (file list, NFO, comments, similar) and grab through the internal
    grab endpoint; Newznab rows carry ``url`` and nothing else.
    """

    title: str
    url: str  # NZB download link (already carries the indexer apikey); "" for Atimto
    baselink: str  # indexer's root domain, e.g. "example.com" - for its favicon
    size_str: str = ""  # human-readable, e.g. "1.4 GB"
    age: datetime = UNKNOWN_AGE
    category: str = ""
    details_url: str = ""
    password: int | None = None  # tri-state: None unknown, 0 no, 1 yes, 2 hinted
    # Release-level facts (Atimto filegroups; Newznab may fill some too)
    filegroup_id: int | None = None
    indexer: str = ""  # indexer name that produced this result (badge)
    kind: str = "newznab"  # indexer kind: "newznab" or "atimto"
    size: int = 0  # bytes, for sorting and the size filter
    age_ts: int = 0  # unix timestamp (0 = unknown), for sorting and the age filter
    count_files: int = 0  # files in the release
    has_nfo: bool = False
    num_comments: int = 0
    media_type: str = ""  # heuristic chip: video/audio/... or "" when unknown
    erotic: bool = False  # hide-by-default filter (Tangysoft FilterErotic=false)
    has_par2: bool | None = None  # tri-state: None unknown, False no, True yes
    complete: bool | None = None  # tri-state: None unknown, False partial, True complete
    result_id: str = ""  # stable row id (filegroup id or url) for the UI


class Indexer:
    """One configured newznab endpoint.

    Knows how to build its own request URLs and fetch and parse search results.
    """

    kind = "newznab"

    def __init__(self, name: str, base_url: str, api_path: str, api_key: str):
        self.name = name
        self.api_key = api_key
        self.baselink = get_base_url(base_url)

        base = base_url.strip().rstrip("/")
        if not base.lower().startswith(("http://", "https://")):
            base = "https://" + base
        path = api_path.strip().strip("/")
        self.api_url = f"{base}/{path or 'api'}"

    def _build_url(self, **params) -> str:
        """Compose a request URL against this indexer's API, dropping params whose value is None or empty."""
        query = urllib.parse.urlencode({key: value for key, value in params.items() if value not in (None, "")})
        return f"{self.api_url}?{query}"

    def fetch(self, **params) -> ET.Element:
        """GET this indexer's API."""
        url = self._build_url(apikey=self.api_key, **params)
        headers = {"User-Agent": f"SABnzbd/{sabnzbd.__version__}"}
        logging.debug("Fetching indexer-URL: %s", url)
        try:
            # OptionBool returns an int, but verify requires a bool otherwise it's used as a path
            response = requests.get(
                url,
                headers=headers,
                timeout=DEFAULT_TIMEOUT,
                verify=bool(sabnzbd.cfg.enable_https_verification()),
            )
            response.raise_for_status()
            return parse_xml_response(response.content)
        except requests.HTTPError:
            raise IndexerError(f"Request failed (HTTP {response.status_code})")
        except requests.RequestException as error:
            raise IndexerError(f"Cannot reach indexer: {error}")

    def test(self):
        """Verify that the indexer accepts its configured credentials.
        Some indexers serve t=caps publicly, so also run a minimal search (like Sonarr, etc)"""
        self.fetch(t="caps")
        self.fetch(t="search", limit=1, o="xml")

    def get_categories(self) -> list[ET.Element]:
        """Return the categories advertised by this indexer."""
        logging.debug("Getting categories from indexer %s", self.name)
        try:
            categories = self.fetch(t="caps").findall("./categories/category")
        except Exception as error:
            logging.debug("Could not get categories from indexer %s: %s", self.name, error)
            raise

        logging.debug(
            "Indexer %s reported %s categories and %s subcategories",
            self.name,
            len(categories),
            sum(len(category.findall("subcat")) for category in categories),
        )
        return categories

    def search(self, text: str, category_ids: tuple = ()) -> tuple[list[SearchResult], int | None]:
        """Run one t=search against this indexer; returns (results, reported total)."""
        root = self.fetch(
            t="search",
            q=text,
            cat=",".join(str(cat_id) for cat_id in category_ids) or None,
            limit=SEARCH_LIMIT,
            extended=1,
            o="xml",
        )

        channel = root.find("channel")
        if channel is None:
            return [], None

        results = []
        for item in channel.findall("item"):
            attrs = {
                child.get("name"): child.get("value") or "" for child in item.findall("{*}attr") if child.get("name")
            }
            link = text_from_element(item, "link")
            size = int_conv(attrs.get("size"))
            enclosure = item.find("enclosure")
            if enclosure is not None and enclosure.get("url"):
                link = enclosure.get("url").strip()
                size = int_conv(enclosure.get("length")) or size
            if not link:
                continue
            details_url = valid_details_url(text_from_element(item, "comments"))
            raw_date = attrs.get("usenetdate") or text_from_element(item, "pubDate")
            try:
                age = parsedate_to_datetime(raw_date) if raw_date else UNKNOWN_AGE
            except (TypeError, ValueError):
                age = UNKNOWN_AGE
            if age.tzinfo is None:
                age = age.replace(tzinfo=timezone.utc)
            results.append(
                SearchResult(
                    title=text_from_element(item, "title"),
                    url=link,
                    baselink=self.baselink,
                    size_str=to_units(size, "B"),
                    age=age.astimezone(timezone.utc),
                    age_ts=int(age.astimezone(timezone.utc).timestamp()),
                    category=text_from_element(item, "category"),
                    details_url=details_url,
                    size=size,
                    # Tri-state: "1" = protected, "0" = stated unprotected, absent = unknown
                    password=(
                        None
                        if attrs.get("password") in ("", None)
                        else (1 if int_conv(attrs.get("password")) else 0)
                    ),
                    result_id=link,
                )
            )
        response = channel.find("{*}response")
        return results, int_conv(response.get("total")) if response is not None else None


def indexer_from_values(name: str, kind: str, host: str, api_path: str, api_key: str, app_vers: str = ""):
    """Build the indexer implementation for a set of config values.

    "newznab" (the default) is a standard Newznab HTTP API; "atimto" is
    UseNeXT's binary RPC protocol (sabnzbd.atimto). Atimto's AppVers gate
    version is configurable per indexer; empty means the protocol default.
    """
    if kind == "atimto":
        # Local import: atimto imports from this module, so a top-level import would cycle
        from sabnzbd import atimto

        return atimto.AtimtoIndexer(name, host, app_vers=app_vers or None)
    return Indexer(name, host, api_path, api_key)


def indexer_from_config(conf: config.ConfigIndexer):
    values = conf.get_dict()
    return indexer_from_values(
        values["name"],
        values.get("kind", "newznab"),
        values["host"],
        values["api_path"],
        values["api_key"],
        values.get("app_vers", ""),
    )


class CategoryCache:
    """Cache the merged category tree until indexers are added, removed, or reconfigured."""

    def __init__(self):
        self.lock = Lock()
        self.categories: list[dict] | None = None

    @synchronized()
    def get(self) -> list[dict] | None:
        return self.categories

    @synchronized()
    def set(self, categories: list[dict]):
        self.categories = categories

    @synchronized()
    def clear(self):
        self.categories = None


CATEGORY_CACHE = CategoryCache()


def invalidate_categories():
    CATEGORY_CACHE.clear()


class NzbIndexerSearch:
    """Fans a search out across a set of indexers."""

    def __init__(self):
        self.indexers = sorted(
            (indexer_from_config(indexer) for indexer in config.get_indexers().values() if indexer.enable()),
            key=lambda indexer: indexer.name,
        )

    # --------------------------------------------------------------------- #
    #  Search
    # --------------------------------------------------------------------- #
    async def search(
        self,
        text: str,
        category_ids: list | None = None,
    ) -> tuple[list[SearchResult], int, list[dict]]:
        """Query every enabled indexer and return their latest results.

        Returns (results, reported total, indexer_status). The status list
        reports every indexer on the answer level (File-First concept,
        decision 4): failures, the 400-result cap and binsearch fallbacks -
        so the UI can name problems instead of showing a green checkmark
        for noise.
        """
        text = (text or "").strip()
        category_ids = tuple(category_ids or ())
        if not self.indexers:
            return [], 0, []
        indexers = self.indexers
        if not text:
            # Empty query = "currently popular" discover search (concept A1):
            # only Atimto serves that list; a Newznab indexer with q="" would
            # just answer with its own recent feed, which is not the concept.
            indexers = [indexer for indexer in self.indexers if getattr(indexer, "kind", "newznab") == "atimto"]
            if not indexers:
                return [], 0, []
        logging.info("Searching %s enabled indexers", len(indexers))
        outcomes = await asyncio.gather(*(self._search_one(indexer, text, category_ids) for indexer in indexers))

        results = []
        total_available = 0
        indexer_status = []
        for indexer, outcome in zip(indexers, outcomes):
            indexer_results = outcome["results"]
            results.extend(indexer_results)
            reported_total = outcome["reported_total"]
            total_available += reported_total if reported_total is not None else len(indexer_results)
            indexer_status.append(
                {
                    "name": indexer.name,
                    "kind": getattr(indexer, "kind", "newznab"),
                    "ok": outcome["error"] is None,
                    "error": outcome["error"],
                    "count": len(indexer_results),
                    "capped": bool(getattr(indexer, "capped", False)),
                    "fallback": bool(getattr(indexer, "fallback", False)),
                }
            )
        results.sort(key=lambda result: result.age, reverse=True)
        logging.info("Indexer search returned %s results (%s reported available)", len(results), total_available)
        return results, total_available, indexer_status

    async def _search_one(
        self,
        indexer: Indexer,
        text: str,
        category_ids: tuple,
    ) -> dict:
        """Search one indexer off the event loop; never raises - failures report an error."""
        try:
            logging.debug("Searching indexer %s", indexer.name)
            results, reported_total = await run_in_threadpool(indexer.search, text, category_ids)
            logging.debug("Indexer %s returned %s results", indexer.name, len(results))
            for result in results:
                result.indexer = indexer.name
                result.kind = getattr(indexer, "kind", "newznab")
                if not result.result_id:
                    result.result_id = str(result.filegroup_id) if result.filegroup_id is not None else result.url
            return {"results": results, "reported_total": reported_total, "error": None}
        except IndexerError as error:
            logging.warning(T("Indexer %s search failed: %s"), indexer.name, error)
            return {"results": [], "reported_total": None, "error": str(error)}
        except Exception as error:
            logging.warning(T("Indexer %s search failed: %s"), indexer.name, error)
            logging.debug("Traceback: ", exc_info=True)
            return {"results": [], "reported_total": None, "error": str(error)}

    async def category_tree(self) -> list[dict]:
        """Return the cached category tree, fanning out to indexers concurrently to build it once."""
        if (cached := CATEGORY_CACHE.get()) is not None:
            return cached

        logging.info("Getting categories from %s enabled indexers", len(self.indexers))
        outcomes = await asyncio.gather(
            *(run_in_threadpool(indexer.get_categories) for indexer in self.indexers),
            return_exceptions=True,
        )

        categories = [
            {"id": 1000, "name": "Console", "subcats": []},
            {"id": 2000, "name": "Movies", "subcats": []},
            {"id": 3000, "name": "Audio", "subcats": []},
            {"id": 4000, "name": "PC", "subcats": []},
            {"id": 5000, "name": "TV", "subcats": []},
            {"id": 6000, "name": "XXX", "subcats": []},
            {"id": 7000, "name": "Books", "subcats": []},
            {"id": 8000, "name": "Other", "subcats": []},
        ]
        categories_by_id = {category["id"]: category for category in categories}
        for indexer_categories in outcomes:
            if isinstance(indexer_categories, BaseException):
                continue
            for caps_category in indexer_categories:
                category = categories_by_id.get(int_conv(caps_category.get("id")))
                if category is None:
                    continue
                existing_ids = {subcategory["id"] for subcategory in category["subcats"]}
                for subcategory in caps_category.findall("subcat"):
                    subcategory_id = int_conv(subcategory.get("id"))
                    name = subcategory.get("name")
                    if subcategory_id and name and subcategory_id not in existing_ids:
                        category["subcats"].append({"id": subcategory_id, "name": name})
                        existing_ids.add(subcategory_id)
        for category in categories:
            category["subcats"].sort(key=lambda subcategory: subcategory["id"])

        answered = sum(1 for outcome in outcomes if not isinstance(outcome, BaseException))
        logging.info(
            "Loaded %s subcategories from %s/%s indexers",
            sum(len(category["subcats"]) for category in categories),
            answered,
            len(self.indexers),
        )
        if answered:
            # Don't cache an all-failed round - retry next time instead
            CATEGORY_CACHE.set(categories)
        return categories
