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
sabnzbd.panic - Tell the user why the program cannot start, and launch the browser
"""

import ctypes
import html
import logging
import subprocess
import tempfile
import webbrowser
from pathlib import Path

import sabnzbd
import sabnzbd.cfg as cfg
from sabnzbd.constants import DEF_PORT

MB_ICONERROR = 0x10
MACOS_ALERT = "on run argv\ndisplay alert (item 1 of argv) message (item 2 of argv) as critical\nend run"

PANIC_PAGE = """<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>SABnzbd</title></head>
<body>
<h1>%s</h1>
<p style="white-space: pre-wrap">%s</p>
</body>
</html>
"""


def show_panic(msg: str):
    """Show the message in the way that fits how we are running"""
    try:
        print("\n%s:\n%s" % (T("Fatal error"), msg))
    except (OSError, ValueError):
        # The console is gone or cannot show these characters
        logging.info("Could not print the error to the console")

    if sabnzbd.WIN_SERVICE:
        # A dialog would block forever, because nobody can see it
        sabnzbd.WIN_SERVICE.ErrLogger("Panic exit", msg)
    elif sabnzbd.DAEMON:
        return
    elif sabnzbd.WINDOWS:
        ctypes.windll.user32.MessageBoxW(0, msg, T("Fatal error"), MB_ICONERROR)
    elif sabnzbd.MACOS:
        subprocess.run(["osascript", "-e", MACOS_ALERT, T("Fatal error"), msg])
    elif cfg.autobrowser():
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".html", delete=False) as page:
            page.write(PANIC_PAGE % (html.escape(T("Fatal error")), html.escape(msg)))
        open_browser(Path(page.name).as_uri())


def restart_example(arguments: str) -> str:
    """Explain how to start SABnzbd with these arguments"""
    if sabnzbd.WINDOWS:
        return '%s\n"%s" %s' % (T("Press Startkey+R and type the line (example):"), sabnzbd.MY_FULLNAME, arguments)
    return "%s\n%s %s" % (T("Open a Terminal window and type the line (example):"), sabnzbd.MY_FULLNAME, arguments)


def panic_port(host, port):
    show_panic(
        T("Unable to bind to port %s on %s. Some other software uses the port or SABnzbd is already running.")
        % (port, host)
        + "\n\n"
        + restart_example("--server %s:%s" % (host, int(port) + 1))
    )


def panic_port_permission(host, port):
    show_panic(
        T("Not allowed to bind to port %s on %s. Low ports need elevated privileges.") % (port, host)
        + "\n"
        + T("Use port 1024 or higher, or put a reverse proxy in front of SABnzbd to keep using the low port.")
        + "\n\n"
        + restart_example("--server %s:%s" % (host, DEF_PORT))
    )


def panic_host(host, port):
    show_panic(
        T("%s is not a valid host address for the web interface. Safe values are localhost and 0.0.0.0.") % host
        + "\n\n"
        + restart_example("--server localhost:%s" % port)
    )


def panic_queue(name):
    show_panic(
        T("The queue in %s was saved by another SABnzbd version and cannot be used.") % name
        + "\n"
        + T("Finish the queue with that version first, or erase the current queue and history with --clean.")
        + "\n\n"
        + restart_example("--clean")
    )


def panic_tmpl(name):
    show_panic(T("Cannot find the web interface files in %s. Please install SABnzbd again.") % name)


def panic(reason, remedy=""):
    show_panic("%s\n%s" % (reason, remedy))


def launch_a_browser(url, force=False):
    """Launch a browser pointing to the URL"""
    if (not force and not cfg.autobrowser()) or sabnzbd.DAEMON:
        return

    if "::1" in url and "[::1]" not in url:
        # Get around idiosyncrasy in Python runtime
        url = url.replace("::1", "[::1]")

    if cfg.enable_https() and not cfg.https_port.get_int():
        # Must use https, because http is not available
        url = url.replace("http:", "https:")

    if "localhost" in url and not cfg.ipv6_hosting():
        url = url.replace("localhost", "127.0.0.1")
    open_browser(url)


def open_browser(url: str):
    logging.info("Launching browser with %s", url)
    try:
        if not webbrowser.open(url, 2, True):
            # Normal on headless systems, so not a warning
            logging.info("No browser could be launched")
    except Exception:
        logging.warning(T("Cannot launch the browser, probably not found"))
        logging.info("Traceback: ", exc_info=True)
