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
tests.test_urlgrabber - Testing functions in urlgrabber.py
"""

import gzip
import re
import ssl
import threading
import time

import pytest
import requests
from pytest_httpserver import HTTPServer
from werkzeug import Response

import sabnzbd
import sabnzbd.cfg as cfg
import sabnzbd.config as config
import sabnzbd.urlgrabber as urlgrabber
from sabnzbd.constants import DEF_NETWORKING_TIMEOUT, HIGH_PRIORITY, MAX_URL_FETCHES, DuplicateStatus, Status
from sabnzbd.misc import create_https_certificates
from sabnzbd.nzb import NzbObject, NzbRejected, NzbRejectToHistory
from sabnzbd.nzbparser import AddNzbFileResult
from tests.testhelper import wait_for

NZB_DATA = b"<nzb></nzb>"


def indexer_error(code: int, description: str) -> bytes:
    return b'<?xml version="1.0" encoding="UTF-8"?>\n<error code="%d" description="%s"/>' % (code, description.encode())


@pytest.fixture(scope="module")
def http_server():
    with HTTPServer(host="127.0.0.1", threaded=True) as server:
        yield server


@pytest.fixture(scope="module")
def https_certificate(tmp_path_factory):
    """Paths of a self-signed certificate for 127.0.0.1 and its key"""
    cert_dir = tmp_path_factory.mktemp("https")
    cert_file, key_file = str(cert_dir / "cert.pem"), str(cert_dir / "key.pem")
    assert create_https_certificates(cert_file, key_file)
    return cert_file, key_file


@pytest.fixture(scope="module")
def https_server(https_certificate):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*https_certificate)
    with HTTPServer(host="127.0.0.1", ssl_context=context) as server:
        yield server


class TestURLGrabber:
    """Run the URLGrabber on jobs in the queue, using a local server as the indexer"""

    @pytest.fixture(autouse=True)
    def setup_grabber(self, http_server, tmp_path, mocker):
        http_server.clear()
        self.server = http_server
        self.temp_dir = tmp_path
        mocker.patch("tempfile.tempdir", str(tmp_path))

        # Record what would be added to the queue
        self.added = []
        self.add_result = AddNzbFileResult.OK

        def add_nzbfile(path, **kwargs):
            with open(path, "rb") as nzb_file:
                self.added.append((sabnzbd.filesystem.get_filename(path), nzb_file.read(), kwargs))
            return self.add_result, []

        mocker.patch("sabnzbd.nzbparser.add_nzbfile", side_effect=add_nzbfile)
        self.send_notification = mocker.patch("sabnzbd.notifier.send_notification")
        self.nzb_queue = mocker.patch("sabnzbd.NzbQueue", create=True)

        # Record how long the URLGrabber would sleep before the first job goes to the pool, without really waiting
        self.delay = 0
        real_sleep = time.sleep
        submit = mocker.spy(urlgrabber.ThreadPoolExecutor, "submit")

        def short_sleep(seconds):
            if isinstance(threading.current_thread(), urlgrabber.URLGrabber) and not submit.called:
                self.delay += seconds
            real_sleep(min(seconds, 0.01))

        mocker.patch("time.sleep", side_effect=short_sleep)

    def respond(self, path="/get.nzb", data=NZB_DATA, status=200, headers=None, server=None):
        """Set the response for the path and return its URL"""
        server = server or self.server
        response = Response(data, status=status)
        # Set afterwards, so also the Content-Length can be changed
        response.headers.update(headers or {})
        server.expect_request(path).respond_with_response(response)
        return server.url_for(path)

    @staticmethod
    def create_job(url, **attributes):
        nzo = NzbObject("Trying to fetch", futuretype=True, url=url, status=Status.GRABBING)
        for name, value in attributes.items():
            setattr(nzo, name, value)
        return nzo

    def grab(self, url, other_jobs=(), stop_at_retry=True, expected=1, **attributes):
        """Process a job for the URL, until the expected number is added, or it failed or is scheduled to be retried"""
        nzo = self.create_job(url, **attributes)
        tries = nzo.url_tries
        self.added.clear()
        self.nzb_queue.reset_mock()
        self.nzb_queue.get_urls.return_value = [(job.url, job) for job in (*other_jobs, nzo)]

        def finished():
            retried = stop_at_retry and nzo.url_tries > tries
            return len(self.added) >= expected or self.nzb_queue.fail_to_history.called or retried

        grabber = urlgrabber.URLGrabber()
        grabber.start()
        try:
            wait_for(finished, timeout=10)
        finally:
            grabber.stop()
            grabber.join(timeout=5)
            grabber.pool.shutdown()
        assert not grabber.is_alive()

        # Never leave anything behind
        assert not list(self.temp_dir.iterdir())
        return nzo

    def assert_retry(self, nzo, wait):
        assert nzo.url_wait - time.time() == pytest.approx(wait, abs=10)
        self.nzb_queue.fail_to_history.assert_not_called()

    def assert_failed(self, nzo, msg):
        self.nzb_queue.fail_to_history.assert_called_once_with(nzo)
        assert msg in nzo.fail_msg
        assert nzo.final_name == nzo.url

    # The request

    def test_request(self):
        self.respond("/get.nzb;param")
        self.grab(self.server.url_for("/get.nzb;param?query=1&more=%20#fragment"))
        request, _ = self.server.log[0]
        assert request.path == "/get.nzb;param"
        assert request.query_string == b"query=1&more=%20"
        assert request.user_agent.string == "SABnzbd/%s" % sabnzbd.__version__

    @pytest.mark.parametrize(
        "credentials, username, password",
        [
            ("user:pass@", "user", "pass"),
            ("nobody@example.org:secret!@", "nobody@example.org", "secret!"),
            ("a@B.cd:e@F.gh@", "a@B.cd", "e@F.gh"),
            ("user%40host:p%40s%2Fs@", "user@host", "p@s/s"),
            ("유즈넷:َอักษรไทย@", "유즈넷", "َอักษรไทย"),
        ],
    )
    def test_credentials(self, credentials, username, password):
        url = self.respond()
        self.grab(url.replace("://", "://" + credentials))
        request, _ = self.server.log[0]
        assert (request.authorization.username, request.authorization.password) == (username, password)
        # Should not be part of the requested URL
        assert request.url == url

    @pytest.mark.parametrize("credentials", ["", "user@", ":@"])
    def test_incomplete_credentials(self, credentials):
        self.grab(self.respond().replace("://", "://" + credentials))
        request, _ = self.server.log[0]
        assert "Authorization" not in request.headers

    def test_credentials_after_redirect(self):
        """Only pass on the credentials when redirected to the same server"""
        with HTTPServer(host="127.0.0.1") as other_server:
            for server in (self.server, other_server):
                self.server.clear()
                location = self.respond("/final.nzb", server=server)
                url = self.respond("/get", status=302, headers={"Location": location})
                self.grab(url.replace("://", "://user:pass@"))
                request, _ = server.log[-1]
                assert request.path == "/final.nzb"
                assert ("Authorization" in request.headers) == (server is self.server)

    def test_timeout(self, mocker):
        """Without an explicit timeout, requests could block the URLGrabber forever"""
        get = mocker.patch("requests.get", side_effect=requests.ConnectionError)
        self.grab("http://host/get.nzb")
        assert get.call_args.kwargs["timeout"] == DEF_NETWORKING_TIMEOUT

    @pytest.mark.filterwarnings("ignore:Unverified HTTPS request")
    def test_https_verification(self, https_server, https_certificate, monkeypatch):
        url = self.respond(server=https_server)
        untrusted_msg = "Server 127.0.0.1 uses an untrusted HTTPS certificate"
        self.assert_failed(self.grab(url), untrusted_msg)

        # Changes should be used directly
        cfg.enable_https_verification.set(False)
        self.grab(url)
        assert self.added
        cfg.enable_https_verification.set(True)
        self.assert_failed(self.grab(url), untrusted_msg)

        monkeypatch.setenv("REQUESTS_CA_BUNDLE", https_certificate[0])
        self.grab(url)
        assert self.added

    # The response

    @pytest.mark.parametrize(
        "path, headers, filename",
        [
            # Based on the URL
            ("/files/my%20job.nzb", {}, "my job.nzb"),
            ("/files/my job.nzb", {}, "my job.nzb"),
            ("/files/job.zip", {}, "job.zip.nzb"),
            ("/api", {}, "api.nzb"),
            ("/", {}, "unknown.nzb"),
            # Based on the headers
            ("/api", {"X-DNZB-Name": "my job"}, "my job.nzb"),
            ("/api", {"X-DNZB-Name": "my job.nzb", "Content-Disposition": "filename=other.nzb"}, "my job.nzb"),
            ("/api", {"Content-Disposition": "attachment; filename=job.nzb"}, "job.nzb"),
            ("/api", {"Content-Disposition": 'attachment; filename="my job.nzb"'}, "my job.nzb"),
            ("/api", {"Content-Disposition": "attachment; filename=job.nzb; filename*=UTF-8''other.nzb"}, "job.nzb"),
            ("/api", {"Content-Disposition": "filename=job.nzb;"}, "job.nzb"),
            ("/api", {"Content-Disposition": "filename*=UTF-8''my%20job.nzb"}, "my job.nzb"),
            ("/api", {"Content-Disposition": "attachment; filename=/what/ever/job.nzb"}, "job.nzb"),
            ("/api", {"Content-Disposition": 'attachment; filename="api?t=get&nzbname=job.nzb"'}, "job.nzb"),
            ("/api", {"Content-Disposition": "attachment; filename="}, "api.nzb"),
            # Never outside of the folder, or hidden
            ("/api", {"X-DNZB-Name": "../evil.nzb"}, ".._evil.nzb"),
            ("/api", {"Content-Disposition": "attachment; filename=.job.nzb"}, "job.nzb"),
        ],
    )
    def test_filename(self, path, headers, filename):
        self.respond(path.replace("%20", " "), headers=headers)
        self.grab(self.server.url_for(path))
        assert self.added[0][:2] == (filename, NZB_DATA)

    def test_filename_after_redirect(self):
        location = self.respond("/final.nzb")
        self.grab(self.respond("/get", status=302, headers={"Location": location}))
        assert self.added[0][0] == "final.nzb"

    @pytest.mark.parametrize("filename", ["job.zip", "job.rar", "job.7z", "job.nzb.gz", "job.nzb.bz2"])
    def test_archive(self, filename):
        self.grab(self.respond("/" + filename, data=b"archive"))
        assert self.added[0][:2] == (filename, b"archive")

    def test_compressed_response(self):
        self.grab(self.respond(data=gzip.compress(NZB_DATA), headers={"Content-Encoding": "gzip"}))
        assert self.added[0][:2] == ("get.nzb", NZB_DATA)

    def test_indexer_info(self):
        headers = {
            "X-DNZB-MoreInfo": "info",
            "X-DNZB-ProperName": "proper",
            "X-DNZB-EpisodeName": "episode",
            "X-DNZB-Year": "2026",
            "X-DNZB-Failure": "http://failure",
            "X-DNZB-Details": "http://details",
            "X-DNZB-Password": "secret",
        }
        self.grab(self.respond(headers=headers))
        assert self.added[0][2]["nzo_info"] == {
            "more_info": "info",
            "propername": "proper",
            "episodename": "episode",
            "year": "2026",
            "failure": "http://failure",
            "details": "http://details",
            "password": "secret",
        }

    @pytest.mark.parametrize("header", ["X-DNZB-Category", "category_id"])
    @pytest.mark.parametrize("cat, result", [(None, "movies"), ("*", "movies"), ("tv", "tv")])
    def test_indexer_category(self, header, cat, result):
        self.grab(self.respond(headers={header: "Movies"}), cat=cat)
        assert self.added[0][2]["cat"] == result

    # Adding the result to the queue

    def test_job_settings(self):
        settings = {"cat": "tv", "script": "script.py", "priority": HIGH_PRIORITY, "password": "secret", "nzo_id": "id"}
        url = self.respond()
        self.grab(url, custom_name="My job", repair=True, unpack=True, delete=False, **settings)
        kwargs = self.added[0][2]
        assert kwargs.items() >= {**settings, "pp": 2, "nzbname": "My job", "url": url, "keep": False}.items()

    @pytest.mark.parametrize("duplicate, dup_check", [(None, True), (DuplicateStatus.DUPLICATE_IGNORED, False)])
    def test_duplicate_check(self, duplicate, dup_check):
        self.grab(self.respond(), duplicate=duplicate)
        assert self.added[0][2]["dup_check"] == dup_check

    @pytest.mark.parametrize("result", [AddNzbFileResult.OK, AddNzbFileResult.PREQUEUE_REJECTED])
    def test_finished(self, result):
        self.add_result = result
        assert not self.grab(self.respond()).url_tries
        self.nzb_queue.fail_to_history.assert_not_called()

    @pytest.mark.parametrize(
        "result, msg", [(AddNzbFileResult.ERROR, "failed"), (AddNzbFileResult.NO_FILES_FOUND, "Empty NZB file get.nzb")]
    )
    def test_rejected(self, result, msg):
        self.add_result = result
        self.assert_failed(self.grab(self.respond()), msg)

    def test_retry_incomplete_nzb(self):
        self.add_result = AddNzbFileResult.RETRY
        self.assert_retry(self.grab(self.respond()), 300)

    # Failures and retries

    @pytest.mark.parametrize(
        "status, data, msg",
        [
            (401, b"", "Unauthorized access"),
            ("403 Unauthorized", b"", "Unauthorized access"),
            (404, b"", "File not on server"),
            (200, indexer_error(100, "Incorrect user credentials"), "Incorrect user credentials"),
            (200, indexer_error(300, "No such item"), "No such item"),
            (403, indexer_error(101, "Account suspended"), "Account suspended"),
            (404, indexer_error(300, "No such item"), "No such item"),
        ],
    )
    def test_permanent_failure(self, status, data, msg):
        """Fails directly, no matter what the headers claim"""
        headers = {"Retry-After": "120", "X-DNZB-Name": "job.nzb"}
        self.assert_failed(self.grab(self.respond("/api", data=data, status=status, headers=headers)), msg)

    def test_failure_details(self, mocker):
        """What the user sees in the history, the notification and the mail"""
        cfg.email_endjob.set(1)
        badfetch_mail = mocker.patch("sabnzbd.emailer.badfetch_mail")
        config.ConfigCat("custom", {"script": "cat.py"})
        url = self.respond(status=404)
        nzo = self.grab(url, cat="custom", custom_name="My job", nzo_info={"RSS": "Feed"})
        msg = "URL Fetching failed; File not on server"
        assert nzo.final_name == f"My job - {url}"
        assert nzo.fail_msg == msg
        assert nzo.unpack_info == {"RSS": ["Feed"], "Source": [url, msg]}
        assert nzo.script == "cat.py"
        self.send_notification.assert_called_once_with("URL Fetching failed; ", f"{msg}\n{url}", "failed", "custom")
        badfetch_mail.assert_called_once_with(msg, url)

    @pytest.mark.parametrize("headers", [{"Content-Length": "1000"}, {"Content-Encoding": "gzip"}])
    def test_unreadable_response(self, headers):
        self.assert_failed(self.grab(self.respond(headers=headers)), "Server could not complete request")

    @pytest.mark.parametrize(
        "status, data, headers, tries, wait",
        [
            (500, b"", {}, 0, 60),
            (500, b"", {}, 2, 180),
            (500, b"", {"Content-Length": "1000"}, 0, 60),
            (204, b"", {}, 0, 60),
            # Rate limiting
            (429, b"", {"Retry-After": "120"}, 0, 120),
            (429, b"", {"Retry-After": "Fri, 31 Dec 1999 23:59:59 GMT"}, 0, 60),
            (200, NZB_DATA, {"Retry-After": "120"}, 0, 120),
            # Indexer errors, also if the filename suggests it is an NZB
            (200, indexer_error(500, "Request limit reached"), {"X-DNZB-Name": "job.nzb"}, 0, 60),
            (200, indexer_error(500, "Request limit reached"), {"Retry-After": "120"}, 0, 120),
            (200, indexer_error(900, "Unknown error"), {}, 0, 60),
            (200, b'<error code="100" description="Invalid XML', {}, 0, 60),
            # Not something we can use
            (200, b"<html></html>", {}, 0, 30),
        ],
    )
    def test_retry(self, status, data, headers, tries, wait):
        url = self.respond("/api", data=data, status=status, headers=headers)
        self.assert_retry(self.grab(url, url_tries=tries), wait)
        assert not self.added

    @pytest.mark.parametrize("url", ["http://sabnzbd.invalid/", "http://user:pass@/", "_://127.0.0.1/"])
    def test_retry_without_response(self, url):
        self.assert_retry(self.grab(url), 60)

    def test_next_try(self):
        """The credentials in the URL should still be used"""
        self.server.expect_oneshot_request("/get.nzb").respond_with_data(status=500, headers={"Retry-After": "1"})
        url = self.respond().replace("://", "://user:pass@")
        assert self.grab(url, stop_at_retry=False).url_tries == 1
        assert self.added
        assert [request.authorization.username for request, _ in self.server.log] == ["user", "user"]

    def test_maximum_retries(self):
        url = self.respond(status=500)
        max_tries = cfg.max_url_retries()
        self.assert_retry(self.grab(url, url_tries=max_tries - 1), 60 * max_tries)
        self.assert_failed(self.grab(url, url_tries=max_tries), "Maximum retries")

    def test_retry_after_crash(self, mocker):
        """For example when the disk is full"""
        mocker.patch("sabnzbd.urlgrabber.open", create=True, side_effect=OSError)
        self.assert_retry(self.grab(self.respond()), 60)

    def test_removed_during_fetch(self):
        removed_job = self.create_job(self.server.url_for("/removed.nzb"))

        def remove_job(_):
            removed_job.removed_from_queue = True
            return Response(NZB_DATA)

        self.server.expect_request("/removed.nzb").respond_with_handler(remove_job)
        self.grab(self.respond("/active.nzb"), other_jobs=[removed_job])
        assert [name for name, _, _ in self.added] == ["active.nzb"]

    def test_parallel_fetches(self):
        """A slow response should not hold up the others"""
        paths = ["/%s.nzb" % i for i in range(MAX_URL_FETCHES + 1)]
        slow, *others, above_maximum = paths
        requested = []
        arrived, finished = threading.Semaphore(0), threading.Semaphore(0)
        maximum_checked = threading.Event()

        def respond(request):
            if request.path == slow:
                for _ in others:
                    assert arrived.acquire(timeout=5)
                # Give the one above the maximum the time to show up
                assert not maximum_checked.wait(0.1)
                assert above_maximum not in requested
                maximum_checked.set()
                for _ in (*others, above_maximum):
                    assert finished.acquire(timeout=5)
            else:
                requested.append(request.path)
                arrived.release()
                assert maximum_checked.wait(timeout=5)
                finished.release()
            # The same filename should not be a problem
            return Response(request.path, headers={"X-DNZB-Name": "job"})

        self.server.expect_request(re.compile(".*")).respond_with_handler(respond)
        jobs = [self.create_job(self.server.url_for(path)) for path in paths[:-1]]
        self.grab(self.server.url_for(above_maximum), other_jobs=jobs, expected=len(paths))
        assert sorted(data.decode() for _, data, _ in self.added) == paths

    @pytest.mark.parametrize("status", [200, 404])
    def test_stop_during_fetch(self, status):
        """The job should stay in the queue, whatever the result is"""
        requested, stopped = threading.Event(), threading.Event()

        def respond(_):
            requested.set()
            assert stopped.wait(timeout=5)
            return Response(NZB_DATA, status=status)

        self.server.expect_request("/get.nzb").respond_with_handler(respond)
        job = self.create_job(self.server.url_for("/get.nzb"))
        self.nzb_queue.get_urls.return_value = [(job.url, job)]
        grabber = urlgrabber.URLGrabber()
        grabber.start()
        assert requested.wait(timeout=5)
        grabber.stop()
        stopped.set()
        grabber.join(timeout=5)
        grabber.pool.shutdown()

        # Also when it stops right after the download
        grabber.add_nzb("get.nzb", job.url, job)
        assert not self.added
        self.nzb_queue.fail_to_history.assert_not_called()

    def test_paused_while_waiting_for_worker(self):
        paused_job = self.create_job(self.respond("/paused.nzb"))
        all_busy = threading.Barrier(MAX_URL_FETCHES)

        def respond(_):
            all_busy.wait(timeout=5)
            paused_job.status = Status.PAUSED
            return Response(NZB_DATA)

        self.server.expect_request("/busy.nzb").respond_with_handler(respond)
        busy_jobs = [self.create_job(self.server.url_for("/busy.nzb")) for _ in range(MAX_URL_FETCHES)]
        self.grab(self.respond("/active.nzb"), other_jobs=[*busy_jobs, paused_job], expected=len(busy_jobs) + 1)
        assert "/paused.nzb" not in [request.path for request, _ in self.server.log]

    def test_skip_inactive_jobs(self):
        """Jobs that should not be fetched, should also not hold up the others"""
        inactive_jobs = []
        for _ in range(5):
            inactive_jobs += [
                self.create_job(self.respond("/paused.nzb"), status=Status.PAUSED),
                self.create_job(self.respond("/waiting.nzb"), url_wait=time.time() + 3600),
                self.create_job(self.respond("/removed.nzb"), removed_from_queue=True),
            ]
        self.grab(self.respond("/active.nzb"), other_jobs=inactive_jobs)
        assert [request.path for request, _ in self.server.log] == ["/active.nzb"]
        assert self.delay < 2


class TestAddUrl:
    URL = "http://host/get.nzb"

    @pytest.fixture(autouse=True)
    def setup_queues(self, mocker):
        self.nzb_queue = mocker.patch("sabnzbd.NzbQueue", create=True)
        self.nzb_queue.add.return_value = "nzo_id"
        self.url_grabber = mocker.patch("sabnzbd.URLGrabber", create=True)

    def test_add(self, mocker):
        mocker.patch("sabnzbd.nzb.object.is_valid_script", return_value=True)
        settings = {"pp": 1, "script": "script.py", "cat": "tv", "priority": HIGH_PRIORITY, "password": "secret"}
        nzo_info = {"RSS": "Feed"}
        # Surrounding spaces are easily added when copying a URL
        result = urlgrabber.add_url(" %s " % self.URL, nzbname="My job", nzo_info=nzo_info, **settings)
        assert result == (AddNzbFileResult.OK, ["nzo_id"])
        future_nzo = self.nzb_queue.add.call_args.args[0]
        assert future_nzo.futuretype
        assert {name: getattr(future_nzo, name) for name in settings} == settings
        assert (future_nzo.url, future_nzo.custom_name, future_nzo.nzo_info) == (self.URL, "My job", nzo_info)
        self.url_grabber.add.assert_called_once_with(self.URL, future_nzo)

    def test_not_a_url(self):
        assert urlgrabber.add_url("ftp://host/get.nzb") == (AddNzbFileResult.NO_FILES_FOUND, [])
        self.url_grabber.add.assert_not_called()

    def test_duplicate_check(self, mocker):
        check = mocker.patch.object(NzbObject, "duplicate_check")
        for dup_check in (True, False):
            check.reset_mock()
            urlgrabber.add_url(self.URL, nzbname="My job", dup_check=dup_check)
            assert check.called == dup_check

    def test_duplicate(self, mocker):
        mocker.patch("sabnzbd.urlgrabber.NzbObject", side_effect=NzbRejected)
        assert urlgrabber.add_url(self.URL) == (AddNzbFileResult.ERROR, [])
        self.url_grabber.add.assert_not_called()

    def test_duplicate_to_history(self, mocker):
        nzo = mocker.Mock(nzo_id="failed_id")
        mocker.patch("sabnzbd.urlgrabber.NzbObject", side_effect=NzbRejectToHistory(nzo, "Duplicate"))
        assert urlgrabber.add_url(self.URL) == (AddNzbFileResult.OK, ["failed_id"])
        self.nzb_queue.fail_to_history.assert_called_once_with(nzo)
        self.url_grabber.add.assert_not_called()
