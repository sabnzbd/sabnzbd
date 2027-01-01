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
tests.test_rss - Testing functions in rss.py
"""

import datetime
from datetime import timedelta
from email.utils import format_datetime

import pytest
from pytest_httpserver import HTTPServer
from starlette.datastructures import MultiDict

import sabnzbd.config
import sabnzbd.interface as interface
from sabnzbd.constants import DEFAULT_PRIORITY, FORCE_PRIORITY, HIGH_PRIORITY, LOW_PRIORITY
from sabnzbd.database import HistoryDB
from sabnzbd.rss import FeedRule, ResolvedEntry, RSSReader, RSSRepository, RSSState
from tests.testhelper import httpserver_handler_data_dir, mock_request

NOW = datetime.datetime.now(datetime.UTC)
LINK = "http://example.test/item"


@pytest.fixture
def tmp_rss(tmp_path, monkeypatch):
    db_path = tmp_path / "history.db"
    monkeypatch.setattr(HistoryDB, "db_path", str(db_path))
    monkeypatch.setattr(HistoryDB, "startup_done", False)

    store = HistoryDB()
    repo = RSSRepository(store)
    reader = RSSReader()

    yield repo, reader

    store.close()


def make_entry(feed: str, link: str, **overrides) -> ResolvedEntry:
    values = {"infourl": None, "category": None, "title": link, "size": 1000, "age": NOW, "season": 1, "episode": 1}
    return ResolvedEntry(feed=feed, link=link, **{**values, "state": RSSState.GOOD, **overrides})


def feed_xml(*items: dict) -> str:
    """The items hold the value of every tag, the size ends up in the enclosure"""
    xml = ""
    for item in items:
        tags = {"title": "Show.S01E01.720p", "link": LINK, **item}
        size = tags.pop("size", 0)
        attributes = tags.pop("attributes", {})
        xml += "<item>" + "".join(f"<{tag}>{value}</{tag}>" for tag, value in tags.items())
        xml += "".join(f'<newznab:attr name="{name}" value="{value}"/>' for name, value in attributes.items())
        if size:
            xml += f'<enclosure url="{tags["link"]}" length="{size}" type="application/x-nzb"/>'
        xml += "</item>"
    namespace = 'xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/"'
    return f'<?xml version="1.0"?><rss version="2.0" {namespace}><channel><title>Feed</title>{xml}</channel></rss>'


def serve_feed(httpserver: HTTPServer, path: str, *items: dict) -> str:
    """Make a feed with these items available, returns the URL"""
    httpserver.expect_request(path).respond_with_data(feed_xml(*items), content_type="application/rss+xml")
    return httpserver.url_for(path)


def add_feed(name: str, *uris: str, filters=(), **settings):
    """Add the feed to the config, filters are (cat, pp, script, type, value, priority, enabled)"""
    filters = {f"filter{n}": rss_filter for n, rss_filter in enumerate(filters)}
    sabnzbd.config.ConfigRSS(name, {"uri": list(uris), **settings, **filters})


class TestRSS:
    @pytest.mark.parametrize(
        "file, link, expected",
        [
            (
                "rss_newznab_test.xml",
                "https://cdn.example.com/cdn?t=get&id=FakeKey&apikey=FakeKey",
                {
                    "title": "FakeShow.S04E03.720p.WEB.H264-Obfuscated",
                    "infourl": "https://example.com/download.php?guid=FakeKey",
                    "category": "TV > HD",
                    "cat": "tv",
                    "season": 4,
                    "episode": 3,
                    "size": 1209464000,
                    "age": datetime.datetime(2018, 4, 13, 5, 46, 25, tzinfo=datetime.UTC),
                },
            ),
            (
                # The season and episode in the file are fake
                "rss_nzedb_test.xml",
                "https://example.com/getnzb/FakeKey.nzb&i=46181&r=FakeKey",
                {
                    "title": "Movie.With.a.Dog.2018.720p.BluRay.x264-SPRiNTER",
                    "infourl": "https://example.com/details/FakeKey",
                    "category": "Movies > HD",
                    "cat": "movies",
                    "season": 2018,
                    "episode": 720,
                    "size": 5164539914,
                    "age": datetime.datetime(2019, 3, 2, 17, 18, 7, tzinfo=datetime.UTC),
                },
            ),
            (
                "rss_link.xml",
                "http://LINK",
                {
                    "title": "TITLE",
                    "infourl": "https://sabnzbd.org/rss_link",
                    "size": 200,
                    "age": datetime.datetime(2025, 5, 20, 18, 21, 1, tzinfo=datetime.UTC),
                },
            ),
            (
                "rss_enclosure_multiple.xml",
                "http://NZB_LINK",
                {
                    "title": "TITLE",
                    "infourl": "https://sabnzbd.org/rss_enclosure_multiple",
                    "size": 200,
                    "age": datetime.datetime(2025, 5, 20, 18, 21, 1, tzinfo=datetime.UTC),
                },
            ),
            ("rss_enclosure_no_nzb.xml", None, None),
        ],
    )
    def test_parser(self, httpserver: HTTPServer, tmp_rss, file, link, expected):
        httpserver.expect_request(f"/{file}").respond_with_handler(httpserver_handler_data_dir)
        add_feed("Feed", httpserver.url_for(f"/{file}"))
        repo, reader = tmp_rss
        reader.process_feed("Feed")

        jobs = list(repo.get_feed_jobs("Feed"))
        assert [job.link for job in jobs] == ([link] if link else [])
        for job in jobs:
            assert {name: getattr(job, name) for name in expected} == expected

    def test_parser_links(self, httpserver: HTTPServer, tmp_rss):
        """Only keep links that can be fetched, and only link to info pages that can be opened"""
        url = serve_feed(
            httpserver,
            "/feed",
            {"link": "http://example.test/with space", "guid": "urn:no-url"},
            {"link": "ftp://example.test/item"},
        )
        add_feed("Feed", url)
        repo, reader = tmp_rss
        reader.process_feed("Feed")
        jobs = [(job.link, job.infourl) for job in repo.get_feed_jobs("Feed")]
        assert jobs == [("http://example.test/with%20space", None)]

    def test_filter_rules(self, httpserver: HTTPServer, tmp_rss):
        repo, reader = tmp_rss
        days_old = {days: {"pubDate": format_datetime(NOW - timedelta(days=days))} for days in (2, 20, 60)}
        accept_all = ("A", "*")
        # The index is the one of the rule that decided, which is shown to the user
        cases = (
            ([("A", "good*")], {"title": "Good.Show"}, 0, {"title": "Bad.Show"}, 0),
            ([("R", "bad*"), accept_all], {"title": "Good.Show"}, 1, {"title": "Bad.Show"}, 0),
            ([("M", "re:good|fine"), accept_all], {"title": "Fine.Show"}, 1, {"title": "Bad.Show"}, 0),
            ([("C", "tv*"), accept_all], {"category": "TV > HD"}, 1, {"category": "Movies > HD"}, 0),
            ([("<", "500 M"), accept_all], {"size": 400 * 1024**2}, 1, {"size": 600 * 1024**2}, 0),
            ([(">", "500 M"), accept_all], {"size": 600 * 1024**2}, 1, {"size": 400 * 1024**2}, 0),
            # The size is not always known
            ([(">", "500 M"), accept_all], {"size": 0}, 1, {"size": 400 * 1024**2}, 0),
            ([("F", "S03E08"), accept_all], {"title": "Show.S03E08"}, 1, {"title": "Show.S03E07"}, 0),
            # The episode of the indexer is used before the one in the title
            (
                [("F", "S03E08"), accept_all],
                {"title": "Show.S01E01", "attributes": {"season": "S04", "episode": "E01"}},
                1,
                {"title": "Show.S05E01", "attributes": {"season": "S03", "episode": "E07"}},
                0,
            ),
            ([("S", "Show S03E08")], {"title": "Show.S03E08"}, 0, {"title": "Other.S03E08"}, 0),
            ([("S", "Show S03E08")], {"title": "Show.S04E01"}, 0, {"title": "Show.S03E07"}, 0),
            ([("G", "<30d"), accept_all], days_old[20], 1, days_old[60], 0),
            ([("G", ">10d"), ("G", "<30d"), accept_all], days_old[20], 2, days_old[2], 0),
            # Disabled
            ([("R", "*", "0"), ("A", "good*")], {"title": "Good.Show"}, 1, {"title": "Bad.Show"}, 0),
        )
        for n, (filters, accepted, accepted_by, rejected, rejected_by) in enumerate(cases):
            case, feed = f"{filters} {accepted}", f"Feed{n}"
            url = serve_feed(
                httpserver,
                f"/{feed}",
                {"link": "http://example.test/accepted", **accepted},
                {"link": "http://example.test/rejected", **rejected},
            )
            add_feed(feed, url, filters=[("", "", "", *rule[:2], "", *(rule[2:] or "1")) for rule in filters])
            assert reader.process_feed(feed) == [], case
            assert {job.link: (job.state, job.rule) for job in repo.get_feed_jobs(feed)} == {
                "http://example.test/accepted": (RSSState.GOOD, accepted_by),
                "http://example.test/rejected": (RSSState.BAD, rejected_by),
            }, case

    def test_job_options(self, httpserver: HTTPServer, tmp_rss):
        """The options of the filter are used before those of the feed and the category"""
        sabnzbd.config.ConfigCat("custom", {"pp": "3", "script": "cat.py", "priority": FORCE_PRIORITY})
        repo, reader = tmp_rss
        urls = {
            category: serve_feed(httpserver, f"/{category}", {"category": category} if category else {})
            for category in ("", "TV")
        }
        feed_options = {"cat": "movies", "pp": "1", "script": "feed.py", "priority": LOW_PRIORITY}
        without_cat = {**feed_options, "cat": ""}
        accept = ("A", "*")
        for settings, rule, category, expected in (
            ({}, ("", "", "", *accept, ""), "", (None, None, None, DEFAULT_PRIORITY)),
            ({}, ("", "", "", "A", "other", ""), "TV", ("tv", None, None, DEFAULT_PRIORITY)),
            ({}, ("custom", "", "", *accept, ""), "", ("custom", None, None, DEFAULT_PRIORITY)),
            (feed_options, ("", "", "", *accept, ""), "TV", ("movies", 1, "feed.py", LOW_PRIORITY)),
            (without_cat, ("", "", "", *accept, ""), "TV", ("tv", 1, "feed.py", LOW_PRIORITY)),
            (without_cat, ("", "", "", *accept, ""), "", (None, 1, "feed.py", LOW_PRIORITY)),
            (without_cat, ("", "", "", "A", "other", ""), "", (None, 1, "feed.py", LOW_PRIORITY)),
            ({**feed_options, "cat": "custom"}, ("", "", "", *accept, ""), "", ("custom", 1, "feed.py", LOW_PRIORITY)),
            (feed_options, ("custom", "0", "rule.py", *accept, 1), "TV", ("custom", 0, "rule.py", HIGH_PRIORITY)),
            (feed_options, ("custom", "", "", *accept, ""), "TV", ("custom", 1, "feed.py", LOW_PRIORITY)),
            # The category is only used for the priority if no rule matched
            ({"cat": "custom"}, ("", "", "", *accept, ""), "", ("custom", 3, "cat.py", DEFAULT_PRIORITY)),
            ({"cat": "custom"}, ("", "", "", "A", "other", ""), "", ("custom", 3, "cat.py", FORCE_PRIORITY)),
        ):
            case = f"{settings} {rule} {category}"
            add_feed(case, urls[category], filters=[(*rule, "1")], **settings)
            reader.process_feed(case)
            job = repo.find_job_by_url(case, LINK)
            assert (job.cat, job.pp, job.script, job.priority) == expected, case

    def test_unknown_age(self, httpserver: HTTPServer, tmp_rss):
        """Without a date the age rule does not apply, and the moment it was seen is stored"""
        repo, reader = tmp_rss
        filters = [("", "", "", "G", ">10d", "", "1"), ("", "", "", "A", "*", "", "1")]
        add_feed("Feed", serve_feed(httpserver, "/feed", {}), filters=filters)
        reader.process_feed("Feed")
        job = repo.find_job_by_url("Feed", LINK)
        assert job.is_good
        # The clock is read twice
        assert abs(job.age - job.seen_at) < timedelta(minutes=1)

    def test_age_rule(self):
        # Without a unit it is in days
        month = timedelta(days=30)
        for unit, shorter, longer in (
            ("", timedelta(days=4), timedelta(days=6)),
            ("s", timedelta(seconds=1), timedelta(seconds=20)),
            ("m", timedelta(minutes=4), timedelta(minutes=6)),
            ("h", timedelta(hours=4), timedelta(hours=6)),
            ("d", timedelta(days=4), timedelta(days=6)),
            ("w", timedelta(weeks=4), timedelta(weeks=6)),
            ("mo", 4 * month, 6 * month),
            ("y", 48 * month, 72 * month),
        ):
            # Without a comparator it is the maximum age
            for comparator in (">", ">=", "=>", "<", "<=", "=<", ""):
                value = f"{comparator}5{unit}"
                is_minimum = ">" in comparator
                now = datetime.datetime.now(datetime.UTC)
                assert FeedRule.age_matches(now - longer, value) is is_minimum, value
                assert FeedRule.age_matches(now - shorter, value) is not is_minimum, value

    def test_store_jobs(self, tmp_rss):
        repo, _ = tmp_rss
        for feed in ("A", "B"):
            for n in (1, 2):
                repo.upsert(make_entry(feed, f"http://example.test/{n}", title=f"Title {n}"))
            repo.flag_downloaded(feed, "http://example.test/1")

        job = repo.find_job_by_url("A", "http://example.test/1")
        assert job.is_downloaded
        assert job.downloaded_at is not None
        assert repo.find_job_by_url("A", "http://example.test/3") is None
        assert [job.title for job in repo.get_feed_jobs("A", search="title 2")] == ["Title 2"]

        counts = {(feed, state): 1 for feed in ("A", "B") for state in (RSSState.GOOD, RSSState.DOWNLOADED)}
        assert repo.count_feed_jobs() == counts

        # Cleared downloads are only hidden, so they are not downloaded again
        repo.clear_downloaded("A")
        del counts[("A", RSSState.DOWNLOADED)]
        assert repo.count_feed_jobs() == counts
        assert [job.link for job in repo.get_feed_jobs("A")] == ["http://example.test/2"]
        (archived,) = repo.get_feed_jobs("A", archive=True)
        assert archived.link == "http://example.test/1"
        assert archived.archived_at is not None
        assert repo.find_job_by_url("A", "http://example.test/1").is_downloaded

        repo.clear_feed("A")
        assert repo.get_feeds() == ["B"]
        assert len(list(repo.get_feed_jobs("B"))) == 2

    def test_rename_feed(self, tmp_rss):
        repo, _ = tmp_rss
        for feed, link in (("Old", "shared"), ("Old", "old"), ("New", "shared"), ("Other", "shared"), ("Other", "old")):
            repo.upsert(make_entry(feed, link, title=f"{feed} {link}"))
        repo.rename("Old", "New")
        # The existing job is kept if both have the same link
        assert {job.title for job in repo.get_feed_jobs("New")} == {"New shared", "Old old"}
        assert {job.title for job in repo.get_feed_jobs("Other")} == {"Other shared", "Other old"}
        assert not repo.has_feed("Old")

    def test_remove_obsolete(self, tmp_rss):
        repo, _ = tmp_rss
        for link, state, days in (
            ("listed", RSSState.GOOD, 8),
            ("old-good", RSSState.GOOD, 8),
            ("old-expired", RSSState.EXPIRED, 7.01),
            ("old-downloaded", RSSState.DOWNLOADED, 8),
            ("recent-bad", RSSState.BAD, 1),
            ("recent-expired", RSSState.EXPIRED, 6.99),
            ("recent-downloaded", RSSState.DOWNLOADED, 1),
        ):
            repo.upsert(make_entry("Feed", link, state=state, seen_at=NOW - timedelta(days=days)))

        repo.remove_obsolete("Feed", {"listed"}, purge_downloaded=True)

        assert {job.link: job.state for job in repo.get_feed_jobs("Feed")} == {
            "listed": RSSState.GOOD,
            "recent-bad": RSSState.EXPIRED,
            "recent-expired": RSSState.EXPIRED,
            "recent-downloaded": RSSState.DOWNLOADED,
        }

    def test_purge_removed_feeds(self, tmp_rss):
        repo, _ = tmp_rss
        add_feed("Configured", "http://example.test/rss.xml")
        for feed in ("Configured", "Removed"):
            repo.upsert(make_entry(feed, LINK, seen_at=NOW - timedelta(days=30)))
        repo.purge_removed_feeds()
        assert repo.get_feeds() == ["Configured"]

    def test_starred(self, httpserver: HTTPServer, tmp_rss, mocker):
        """Matches of the first scan are starred, and only downloaded when forced"""
        repo, reader = tmp_rss
        add_url = mocker.patch("sabnzbd.urlgrabber.add_url")
        add_feed("Feed", serve_feed(httpserver, "/feed", {}))

        for ignore_first in (True, False):
            assert reader.process_feed("Feed", download=True, ignore_first=ignore_first) == []
            job = repo.find_job_by_url("Feed", LINK)
            assert job.is_good
            assert job.is_starred
            assert job.downloaded_at is None
        add_url.assert_not_called()

        assert reader.process_feed("Feed", download=True, force=True) == []
        add_url.assert_called_once()
        job = repo.find_job_by_url("Feed", LINK)
        assert job.is_downloaded
        assert job.downloaded_at is not None
        assert not job.is_starred

    def test_scheduled_run(self, httpserver: HTTPServer, tmp_rss, mocker):
        """Only reads the enabled feeds, and does not download what was already in a new feed"""
        repo, reader = tmp_rss
        add_url = mocker.patch("sabnzbd.urlgrabber.add_url")
        url = serve_feed(httpserver, "/feed", {})
        add_feed("Enabled", url, enable="1")
        add_feed("Disabled", url, enable="0")
        reader.run()
        assert [(job.feed, job.is_starred) for job in repo.get_feed_jobs()] == [("Enabled", True)]
        add_url.assert_not_called()

    def test_multiple_uris(self, httpserver: HTTPServer, tmp_rss):
        """The same release on two indexers is one job, with at most 5% difference in size"""
        repo, reader = tmp_rss
        urls = [
            serve_feed(
                httpserver,
                f"/{indexer}",
                {"title": "Shared", "link": "http://example.test/shared"},
                {"title": "Release", "link": f"http://example.test/release-{indexer}", "size": release_size},
                {"title": "Other", "link": f"http://example.test/other-{indexer}", "size": other_size},
            )
            for indexer, release_size, other_size in (("a", 1000, 1000), ("b", 1040, 1060))
        ]
        add_feed("Feed", *urls)
        reader.process_feed("Feed")
        assert sorted(job.link.rpartition("/")[2] for job in repo.get_feed_jobs("Feed")) == [
            "other-a",
            "other-b",
            "release-a",
            "shared",
        ]

        # Jobs of other feeds are also duplicates
        add_feed("Second", *urls)
        repo.clear_feed("Feed")
        repo.upsert(make_entry("Feed", "http://example.test/elsewhere", title="Release"))
        reader.process_feed("Second")
        assert sorted(job.link.rpartition("/")[2] for job in repo.get_feed_jobs("Second")) == [
            "other-a",
            "other-b",
            "shared",
        ]

    def test_failing_uri(self, httpserver: HTTPServer, tmp_rss):
        """The other URIs are still read out, but links that are missing are not removed"""
        repo, reader = tmp_rss
        httpserver.expect_request("/error").respond_with_data("", status=500)
        httpserver.expect_request("/login").respond_with_data("", status=401)
        uris = [
            serve_feed(httpserver, "/empty"),
            httpserver.url_for("/error"),
            httpserver.url_for("/login"),
            serve_feed(httpserver, "/good", {}),
            httpserver.url_for("/truncated"),
        ]
        truncated = feed_xml({"title": "Truncated", "link": "http://example.test/truncated"}).removesuffix(
            "</channel></rss>"
        )
        httpserver.expect_request("/truncated").respond_with_data(truncated, content_type="application/rss+xml")
        add_feed("Feed", *uris)
        old_link = "http://example.test/old"
        repo.upsert(make_entry("Feed", old_link, state=RSSState.DOWNLOADED, seen_at=NOW - timedelta(days=30)))

        assert reader.process_feed("Feed") == [
            f"RSS Feed {uris[0]} was empty",
            f"Server side error (server code 500); could not get Feed on {uris[1]}",
            f"Do not have valid authentication for feed {uris[2]}",
        ]
        # Everything that could be read is used
        assert {job.link for job in repo.get_feed_jobs("Feed")} == {LINK, old_link, "http://example.test/truncated"}

    def test_expired_jobs(self, httpserver: HTTPServer, tmp_rss):
        """Only a readout can purge expired jobs, or restore them if they are listed again"""
        repo, reader = tmp_rss
        add_feed("Feed", serve_feed(httpserver, "/feed", {}))
        old_link = "http://example.test/old"
        for link in (LINK, old_link):
            repo.upsert(make_entry("Feed", link, state=RSSState.EXPIRED, seen_at=NOW - timedelta(days=8)))

        expired = {LINK: RSSState.EXPIRED, old_link: RSSState.EXPIRED}
        for readout, expected in ((False, expired), (True, {LINK: RSSState.GOOD})):
            assert reader.process_feed("Feed", readout=readout) == []
            assert {job.link: job.state for job in repo.get_feed_jobs("Feed")} == expected, readout

    @pytest.mark.config({"email_rss": True})
    def test_downloaded_item_still_in_feed_is_not_redownloaded(self, httpserver: HTTPServer, tmp_rss, mocker):
        """An item that stays in the feed must survive the retention period and not be grabbed twice."""
        repo, reader = tmp_rss
        add_feed("Feed", serve_feed(httpserver, "/feed", {}))
        add_url = mocker.patch("sabnzbd.urlgrabber.add_url")
        rss_mail = mocker.patch("sabnzbd.emailer.rss_mail")
        assert reader.process_feed("Feed", download=True) == []
        add_url.assert_called_once()

        # Pretend the item was downloaded longer ago than the retention period, while
        # it is still being served by the feed
        stale = int((NOW - timedelta(days=30)).timestamp())
        repo.db.execute("UPDATE rss SET seen_at = ?", (stale,))

        # Still being listed should refresh seen_at instead of purging the job,
        # so it must not be picked up as a new job on the next scans
        for _ in range(2):
            assert reader.process_feed("Feed", download=True) == []
            job = repo.find_job_by_url("Feed", LINK)
            assert job.is_downloaded
            assert job.seen_at.timestamp() > stale
        add_url.assert_called_once()
        rss_mail.assert_called_once_with("Feed", ["Show.S01E01.720p"])

    @pytest.mark.parametrize("fetch_duplicates", [False, True])
    def test_download_settings(self, httpserver: HTTPServer, tmp_rss, mocker, fetch_duplicates):
        _, reader = tmp_rss
        add_feed(
            "Feed",
            serve_feed(httpserver, "/feed", {}),
            filters=[("tv", "1", "rss.py", "A", "*", HIGH_PRIORITY, "1")],
            fetch_duplicates=fetch_duplicates,
        )
        add_url = mocker.patch("sabnzbd.urlgrabber.add_url")
        reader.process_feed("Feed", download=True)
        # Same for the manual Download button
        params = {"feed": "Feed", "url": LINK, "nzbname": "Show.S01E01.720p"}
        interface.config_rss_download(mock_request(method="POST", params=params))

        expected_call = mocker.call(
            LINK,
            pp=1,
            script="rss.py",
            cat="tv",
            priority=HIGH_PRIORITY,
            nzbname="Show.S01E01.720p",
            nzo_info={"RSS": "Feed"},
            dup_check=not fetch_duplicates,
        )
        assert add_url.call_args_list == [expected_call, expected_call]

    # Newznab category lists contain commas, so each URL must stay intact
    FEED_URIS = ["http://example.test/rss?t=5030,5040", "http://other.test/rss"]

    def test_add_feed_with_multiple_uris(self, tmp_rss, mocker):
        add_feed("Existing", "http://example.test/existing")
        mocker.patch("sabnzbd.config.save_config")
        mocker.patch.object(sabnzbd, "RSSReader", create=True)
        params = MultiDict(
            [
                ("feed_new_name", "New"),
                ("enable", "1"),
                ("uri", self.FEED_URIS[0]),
                ("uri", " "),
                ("uri", self.FEED_URIS[1]),
            ]
        )
        request = mock_request(method="POST", params=params)
        request.session = {}
        interface.config_rss_add_rss_feed(request)
        feed = sabnzbd.config.get_rss()["New"]
        assert feed.uri() == self.FEED_URIS
        assert feed.enable()

        # A feed without URL is not created
        request = mock_request(method="POST", params=MultiDict([("feed_new_name", "NoUrl"), ("uri", " ")]))
        interface.config_rss_add_rss_feed(request)
        assert "NoUrl" not in sabnzbd.config.get_rss()

    def test_save_feed_with_multiple_uris(self, mocker):
        add_feed("Feed", "http://example.test/old")
        sabnzbd.config.get_rss()["Feed"].enable.set(True)
        mocker.patch("sabnzbd.config.save_config")
        params = MultiDict([("feed", "Feed"), ("uri", self.FEED_URIS[0]), ("uri", ""), ("uri", self.FEED_URIS[1])])
        interface.config_rss_save_rss_feed(mock_request(method="POST", params=params))
        feed = sabnzbd.config.get_rss()["Feed"]
        assert feed.uri() == self.FEED_URIS
        # The Enabled switch was off
        assert not feed.enable()

        # Without any URL the stored ones are kept, the rest is still saved
        params = MultiDict([("feed", "Feed"), ("uri", " "), ("enable", "1")])
        interface.config_rss_save_rss_feed(mock_request(method="POST", params=params))
        assert feed.uri() == self.FEED_URIS
        assert feed.enable()

    def test_update_feed_keeps_uris(self, mocker):
        add_feed("Feed", "http://example.test/old")
        sabnzbd.config.get_rss()["Feed"].uri.set(self.FEED_URIS)
        mocker.patch("sabnzbd.config.save_config")
        params = MultiDict([("feed", "Feed"), ("priority", "1")])
        interface.config_rss_upd_rss_feed(mock_request(method="POST", params=params))
        feed = sabnzbd.config.get_rss()["Feed"]
        assert feed.uri() == self.FEED_URIS
        assert feed.priority() == 1
