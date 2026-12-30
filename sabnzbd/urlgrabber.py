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
sabnzbd.urlgrabber - Queue for grabbing NZB files from websites
"""

import os
import time
import logging
import queue
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from email import message_from_string
from tempfile import TemporaryDirectory
from threading import Thread
from typing import Optional

import requests

import sabnzbd
from sabnzbd.constants import (
    DEF_NETWORKING_TIMEOUT,
    MAX_URL_FETCHES,
    VALID_NZB_FILES,
    Status,
    VALID_ARCHIVES,
    DuplicateStatus,
)
import sabnzbd.misc as misc
import sabnzbd.filesystem
import sabnzbd.cfg as cfg
import sabnzbd.emailer as emailer
import sabnzbd.notifier as notifier
from sabnzbd.decorators import NZBQUEUE_LOCK
from sabnzbd.encoding import utob
from sabnzbd.nzbparser import AddNzbFileResult
from sabnzbd.nzb import NzbObject, NzbRejected, NzbRejectToHistory, NzoInfo
from sabnzbd.nzbsearch import IndexerError, parse_xml_response

# Response headers of the indexer that are stored in the nzo_info
NZO_INFO_HEADERS = {
    "x-dnzb-moreinfo": "more_info",
    "x-dnzb-propername": "propername",
    "x-dnzb-episodename": "episodename",
    "x-dnzb-year": "year",
    "x-dnzb-failure": "failure",
    "x-dnzb-details": "details",
    "x-dnzb-password": "password",
}


class URLGrabber(Thread):
    def __init__(self):
        super().__init__()
        self.queue: queue.Queue[tuple[Optional[str], Optional[NzbObject]]] = queue.Queue()
        self.pool = ThreadPoolExecutor(MAX_URL_FETCHES)
        self.shutdown = False

    def add(self, url: str, future_nzo: NzbObject, when: Optional[int] = None):
        """Add an URL to the URLGrabber queue, 'when' is seconds from now"""
        if when:
            # Always increase counter
            future_nzo.url_tries += 1

            # Too many tries? Cancel
            if future_nzo.url_tries > cfg.max_url_retries():
                self.fail_to_history(future_nzo, url, T("Maximum retries"))
                return

            future_nzo.url_wait = time.time() + when

        self.queue.put((url, future_nzo))

    def stop(self):
        self.shutdown = True
        self.queue.put((None, None))

    def retry(self, url: str, future_nzo: NzbObject, wait: int = 0):
        """Retry after the requested number of seconds, by default increasing with every try"""
        wait = wait or DEF_NETWORKING_TIMEOUT * (future_nzo.url_tries + 1)
        logging.info("Retry URL %s after %s sec", url, wait)
        self.add(url, future_nzo, wait)

    def run(self):
        # Read all URL's to grab from the queue
        for url, future_nzo in sabnzbd.NzbQueue.get_urls():
            self.add(url, future_nzo)

        # Start fetching
        while not self.shutdown:
            # Set NzbObject object to None so reference from this thread
            # does not keep the object alive in the future (see #1628)
            future_nzo = None
            url, future_nzo = self.queue.get()

            if not url:
                # stop signal, go test self.shutdown
                continue

            if future_nzo.removed_from_queue:
                logging.debug("Dropping URL %s, job entry missing", url)
                continue

            # Re-queue when paused or too early
            if future_nzo.status == Status.PAUSED or (future_nzo.url_wait and future_nzo.url_wait > time.time()):
                self.add(url, future_nzo)
                # Go through all waiting URLs once per second, so they do not hold up new ones
                time.sleep(1.0 / self.queue.qsize())
                continue

            self.pool.submit(self.process, url, future_nzo)

        self.pool.shutdown(wait=False, cancel_futures=True)

    def process(self, url: str, future_nzo: NzbObject):
        """Fetch the URL and add the result to the queue, runs inside the pool"""
        # Let the URLGrabber decide again if something changed while waiting for a worker
        if future_nzo.status == Status.PAUSED or future_nzo.removed_from_queue:
            self.add(url, future_nzo)
            return

        try:
            # Different NZB's can have the same filename, so they need their own folder
            with TemporaryDirectory(ignore_cleanup_errors=True) as folder:
                if path := self.fetch(url, future_nzo, folder):
                    self.add_nzb(path, url, future_nzo)
        except Exception:
            logging.error(T("URLGRABBER CRASHED"), exc_info=True)
            self.retry(url, future_nzo)

    def fetch(self, url: str, future_nzo: NzbObject, folder: str) -> Optional[str]:
        """Download the URL and return the path of the resulting file,
        or None if it failed or needs to be retried"""
        logging.info("Grabbing URL %s", url)
        try:
            # Credentials inside the URL can only be latin-1 in requests, so supply them separately
            auth = None
            parsed_url = urllib.parse.urlparse(url)
            if parsed_url.username and parsed_url.password:
                username = urllib.parse.unquote(parsed_url.username)
                password = urllib.parse.unquote(parsed_url.password)
                auth = (utob(username), utob(password))
            response = requests.get(
                url,
                auth=auth,
                headers={"User-Agent": "SABnzbd/%s" % sabnzbd.__version__},
                timeout=DEF_NETWORKING_TIMEOUT,
                verify=bool(cfg.enable_https_verification()),
                stream=True,
            )
        except Exception as e:
            # Cannot list exceptions here, because of unpredictability over platforms
            logging.debug('Error "%s" trying to get the url %s', e, url)
            if "CERTIFICATE_VERIFY_FAILED" in str(e):
                # After a redirect this can be another server than the one in the URL
                host = urllib.parse.urlparse(e.request.url).hostname
                msg = T("Server %s uses an untrusted HTTPS certificate") % host
                msg += " - https://sabnzbd.org/certificate-errors"
                self.fail_to_history(future_nzo, url, msg)
            else:
                self.retry(url, future_nzo)
            return None

        with response:
            logging.debug("Received status %s (%s) for %s", response.status_code, response.reason, url)
            try:
                data = response.content
            except requests.RequestException:
                data = None

        # Keep the job in the queue to fetch it after the next start, because it could get lost during the shutdown
        if self.shutdown:
            return None

        # Newznab indexers report errors as XML, usually with a regular HTTP 200 status.
        # Only look at the start, so we never parse a whole NZB.
        temporary_error = False
        if data and b"<error" in data[:500]:
            try:
                parse_xml_response(data)
            except IndexerError as e:
                logging.info("Indexer reported error %s: %s", e.code, e)
                if e.permanent:
                    self.fail_to_history(future_nzo, url, str(e))
                    return None
                temporary_error = True

        wait = misc.int_conv(response.headers.get("retry-after"))
        if response.status_code == 401 or "unauthorized" in str(response.reason).lower():
            # Some indexers use another status code, for example "403 Unauthorized"
            self.fail_to_history(future_nzo, url, T("Unauthorized access"))
        elif response.status_code == 404:
            self.fail_to_history(future_nzo, url, T("File not on server"))
        elif temporary_error or wait or response.status_code != 200:
            # Some sites use retry-after for rate-limiting, even when the status is OK
            self.retry(url, future_nzo, wait)
        elif data is None:
            self.fail_to_history(future_nzo, url, T("Server could not complete request"))
        else:
            return self.save_response(response, url, future_nzo, folder)
        return None

    def save_response(self, response: requests.Response, url: str, future_nzo: NzbObject, folder: str) -> Optional[str]:
        """Process the headers and save the data, returns the path or None if it needs to be retried"""
        headers = response.headers
        for header, key in NZO_INFO_HEADERS.items():
            if value := headers.get(header):
                future_nzo.nzo_info[key] = value

        # Use indexer category in case no specific one was set
        if future_nzo.cat in (None, "*"):
            future_nzo.cat = (
                misc.cat_convert(headers.get("x-dnzb-category"))
                or misc.cat_convert(headers.get("category_id"))
                or future_nzo.cat
            )

        filename = get_filename_from_response(url, response)
        if sabnzbd.filesystem.get_ext(filename) != ".nzb" and b"<nzb" in response.content:
            filename = (filename or "unknown") + ".nzb"

        # Sanitize filename (also removing forbidden Windows-names)
        filename = sabnzbd.filesystem.sanitize_filename(filename)
        if sabnzbd.filesystem.get_ext(filename) not in VALID_ARCHIVES + VALID_NZB_FILES:
            logging.info("Unknown filetype when fetching NZB: %s", filename)
            self.retry(url, future_nzo, 30)
            return None

        path = os.path.join(folder, filename)
        with open(path, "wb") as temp_nzb:
            temp_nzb.write(response.content)
        return path

    def add_nzb(self, path: str, url: str, future_nzo: NzbObject):
        """Replace the placeholder by the job(s) from the downloaded file"""
        # Locked, so that changes to the future_nzo are picked up by the new nzo
        with NZBQUEUE_LOCK:
            if self.shutdown or future_nzo.removed_from_queue:
                logging.debug("Dropping URL %s, job was removed or we are shutting down", url)
                res = None
            else:
                res, _ = sabnzbd.nzbparser.add_nzbfile(
                    path,
                    pp=future_nzo.pp,
                    script=future_nzo.script,
                    cat=future_nzo.cat,
                    priority=future_nzo.priority,
                    nzbname=future_nzo.custom_name,
                    nzo_info=future_nzo.nzo_info,
                    url=future_nzo.url,
                    keep=False,
                    password=future_nzo.password,
                    nzo_id=future_nzo.nzo_id,
                    # If the user resumed a duplicate detected URL, skip the check
                    dup_check=future_nzo.duplicate != DuplicateStatus.DUPLICATE_IGNORED,
                )

        if res is AddNzbFileResult.RETRY:
            logging.info("Incomplete NZB from %s", url)
            self.retry(url, future_nzo, 300)
        elif res is AddNzbFileResult.ERROR:
            # Error already thrown
            self.fail_to_history(future_nzo, url)
        elif res is AddNzbFileResult.PREQUEUE_REJECTED:
            # Pre-queue script rejected the NZB - silently discard (normal behavior)
            logging.info("Pre-queue script rejected NZB from %s", url)
        elif res is AddNzbFileResult.NO_FILES_FOUND:
            # No NZB-files inside archive
            msg = T("Empty NZB file %s") % sabnzbd.filesystem.get_filename(path)
            self.fail_to_history(future_nzo, url, msg)

    @staticmethod
    def fail_to_history(nzo: NzbObject, url: str, msg: str = ""):
        """Create History entry for failed URL Fetch
        msg: message to be logged
        """
        # Overwrite the "Trying to fetch" temporary name
        nzo.filename = url
        nzo.final_name = url
        if nzo.custom_name:
            # Try to set a nice name, if available
            nzo.final_name = "%s - %s" % (nzo.custom_name, url)

        msg = T("URL Fetching failed; %s") % msg

        # Add RSS source
        if rss_feed := nzo.nzo_info.get("RSS"):
            nzo.set_unpack_info("RSS", rss_feed, unique=True)

        # Mark as failed and set the info why
        nzo.set_unpack_info("Source", url)
        nzo.set_unpack_info("Source", msg)
        nzo.fail_msg = msg

        notifier.send_notification(T("URL Fetching failed; %s") % "", "%s\n%s" % (msg, url), "failed", nzo.cat)
        if cfg.email_endjob() > 0:
            emailer.badfetch_mail(msg, url)

        # Parse category to make sure script is set correctly after a grab
        nzo.cat, _, nzo.script, _ = misc.cat_to_opts(nzo.cat, script=nzo.script)

        # Add to history and run script if desired
        sabnzbd.NzbQueue.fail_to_history(nzo)


def get_filename_from_response(url: str, response: requests.Response) -> str:
    """Use the filename supplied by the indexer, or otherwise the one in the URL"""
    if filename := response.headers.get("x-dnzb-name"):
        if not filename.endswith(".nzb"):
            filename += ".nzb"
    elif disposition := response.headers.get("content-disposition"):
        # Adapted from HTTPie, "attachment" is needed to parse headers that only consist of a filename*
        message = message_from_string(f"Content-Disposition: attachment; {disposition}")
        filename = sabnzbd.filesystem.get_filename(message.get_filename("")).lstrip(".").strip()

    if filename:
        # Sometimes the filename contains the full URL, duh!
        return filename.split("&nzbname=", 1)[-1]

    filename = sabnzbd.filesystem.get_filename(urllib.parse.unquote(url))
    # If the URL has no useful extension, maybe the URL we were redirected to has a better filename?
    if sabnzbd.filesystem.get_ext(filename) not in VALID_NZB_FILES + VALID_ARCHIVES:
        filename = sabnzbd.filesystem.get_filename(urllib.parse.unquote(response.url))
    return filename


def add_url(
    url: str,
    pp: Optional[int | str] = None,
    script: Optional[str] = None,
    cat: Optional[str] = None,
    priority: Optional[int | str] = None,
    nzbname: Optional[str] = None,
    password: Optional[str] = None,
    nzo_info: Optional[NzoInfo] = None,
    dup_check: bool = True,
) -> tuple[AddNzbFileResult, list[str]]:
    """Add NZB based on a URL, attributes optional"""
    url = url.strip()
    if not url.lower().startswith("http"):
        return AddNzbFileResult.NO_FILES_FOUND, []

    # Base conversion of input
    cat, pp, script = misc.cat_pp_script_sanitizer(cat, pp, script)

    # Generate the placeholder
    logging.debug("Creating placeholder NZO for %s", url)
    msg = T("Trying to fetch NZB from %s") % url
    try:
        future_nzo = NzbObject(
            filename=msg,
            pp=pp,
            script=script,
            futuretype=True,
            cat=cat,
            url=url,
            priority=priority,
            password=password,
            nzbname=nzbname,
            status=Status.GRABBING,
            nzo_info=nzo_info,
            dup_check=dup_check,
        )
    except NzbRejected:
        # Rejected as duplicate
        return AddNzbFileResult.ERROR, []
    except NzbRejectToHistory as err:
        # Duplicate directed to history
        sabnzbd.NzbQueue.fail_to_history(err.nzo)
        return AddNzbFileResult.OK, [err.nzo.nzo_id]

    # Success
    nzo_id = sabnzbd.NzbQueue.add(future_nzo)
    sabnzbd.URLGrabber.add(url, future_nzo)
    return AddNzbFileResult.OK, [nzo_id]
