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
sabnzbd.api - api
"""

import os
import sys
import inspect
import logging
import re
import gc
import socket
import tempfile
import time
import getpass
import json
import urllib.parse
from dataclasses import asdict
from threading import Thread
from typing import Any, Callable, NamedTuple, Optional, TypeAlias, Awaitable

from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import QueryParams, UploadFile
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response, StreamingResponse

import sabnzbd
from sabnzbd.constants import (
    VALID_ARCHIVES,
    VALID_NZB_FILES,
    Status,
    FORCE_PRIORITY,
    NORMAL_PRIORITY,
    INTERFACE_PRIORITIES,
    KIBI,
    MEBI,
    GIGI,
    AddNzbFileResult,
    PP_LOOKUP,
    STAGES,
    DEF_NETWORKING_TEST_TIMEOUT,
    DEF_PIPELINING_REQUESTS,
)
import sabnzbd.config as config
import sabnzbd.cfg as cfg
from sabnzbd.skintext import SKIN_TEXT
from sabnzbd.utils.diskspeed import diskspeedmeasure
from sabnzbd.internetspeed import internetspeed
from sabnzbd.utils.getperformance import getpystone
from sabnzbd.misc import (
    loadavg,
    to_units,
    int_conv,
    create_https_certificates,
    calc_age,
    opts_to_pp,
    format_time_left,
    is_none,
    history_updated,
    request_repair,
    change_queue_complete_action,
    clean_comma_separated_list,
    match_str,
    bool_conv,
    get_platform_description,
    helpful_warning,
    is_loopback_addr,
    is_lan_addr,
)
from sabnzbd.filesystem import (
    diskspace_all,
    get_ext,
    clip_path,
    remove_all,
    list_scripts,
    purge_log_files,
    pathbrowser,
    same_directory,
)
from sabnzbd.encoding import xml_name, utob
from sabnzbd.getipaddress import local_ipv4, public_ipv4, public_ipv6, dnslookup, active_socks5_proxy
from sabnzbd.lang import is_rtl
from sabnzbd.nzb import NzbObject, TryList
from sabnzbd.nzb.object import nzo_info_url_info
from sabnzbd.newswrapper import NewsWrapper, NNTPPermanentError
import sabnzbd.emailer
import sabnzbd.sorting
import sabnzbd.nzbsearch

# Type handler shorthands
SyncHandler: TypeAlias = Callable[[str, QueryParams], Response]
AsyncHandler: TypeAlias = Callable[[str, QueryParams], Awaitable[Response]]
ApiHandler: TypeAlias = SyncHandler | AsyncHandler


class ApiEntry(NamedTuple):
    """A single api-call. Handlers take the first parameter the call did not
    consume for routing, plus the full set of request parameters."""

    handler: ApiHandler
    access_level: int
    config_locked: bool = False


# The api is addressed as mode(+name), so calls are keyed on both. An empty name is
# the entry for the mode itself, and doubles as the fallback for an unknown name.
ApiHandlerTable: TypeAlias = dict[tuple[str, str], ApiEntry]

##############################################################################
# API error messages
##############################################################################
_MSG_NO_VALUE = "expects one parameter"
_MSG_NO_VALUE2 = "expects two parameters"
_MSG_INT_VALUE = "expects integer value"
_MSG_NO_ITEM = "item does not exist"
_MSG_NOT_IMPLEMENTED = "not implemented"
_MSG_NO_FILE = "no file given"
_MSG_NO_PATH = "file does not exist"
_MSG_OUTPUT_FORMAT = "Format not supported"
_MSG_NO_SUCH_CONFIG = "Config item does not exist"
_MSG_CONFIG_LOCKED = "Configuration locked"


def _api_lookup(mode: str, name: str, value: str = "") -> tuple[ApiEntry, str]:
    """Resolve a call to its entry, plus the first parameter routing did not consume.
    A call routed on mode and name passes "value" to its handler, one routed on mode
    alone still has "name" free to use as a parameter. An unknown name falls back to
    the entry for the mode itself, so it lands on the same handler and access level as
    an omitted one. Used by both resolve_api_call() and api_level(), so the access
    check and the dispatch can never disagree about which entry, and therefore which
    access level, a call resolves to."""
    if name and (entry := _api_table.get((mode, name))):
        return entry, value
    return _api_table.get((mode, ""), _API_UNDEFINED), name


def resolve_api_call(kwargs: QueryParams) -> tuple[ApiEntry, str]:
    """Resolve a request's parameters to the ApiEntry that will handle it and the
    first parameter its handler receives. The /api route resolves the call once here
    for its access check (see check_apikey) and hands the result straight to
    api_handler, so the api table is consulted only once per request."""
    return _api_lookup(kwargs.get("mode", ""), kwargs.get("name", ""), kwargs.get("value", ""))


async def api_handler(kwargs: QueryParams, resolved: Optional[tuple[ApiEntry, str]] = None) -> Response:
    """API Dispatcher. Coroutine handlers (e.g. shutdown) are awaited on the
    event loop; plain sync handlers are executed in the threadpool so blocking
    work (disk, database, network tests, benchmarks) cannot stall the loop.
    This also allows incremental conversion of handlers to native async.

    The /api route already resolved the call for its access check and passes the
    result as "resolved"; other callers omit it and the call is resolved here."""
    entry, argument = resolved if resolved is not None else resolve_api_call(kwargs)

    if entry.config_locked and cfg.configlock():
        return report(kwargs, _MSG_CONFIG_LOCKED)

    if inspect.iscoroutinefunction(entry.handler):
        return await entry.handler(argument, kwargs)
    return await run_in_threadpool(entry.handler, argument, kwargs)


async def halt_and_shutdown():
    """Single implementation for both the /shutdown route and mode=shutdown API-call.
    Persist all state before replying, matching the pre-uvicorn behaviour where the
    request blocked until shutdown had saved everything. Run halt() off the event
    loop so we don't block it. The web server itself cannot be stopped from within
    its own event loop, so that part is deferred to a separate thread."""
    if not sabnzbd.SABSTOP:
        if sabnzbd.WEB_SERVER:
            sabnzbd.WEB_SERVER.stop_accepting_connections()
        await run_in_threadpool(sabnzbd.halt)
        Thread(target=sabnzbd.shutdown_program).start()


def _api_get_config(name: str, kwargs: QueryParams) -> Response:
    """API: accepts keyword, section"""
    data = config.get_dconfig(kwargs.get("section"), kwargs.get("keyword"))
    return report(kwargs, keyword="config", data=data)


def _api_set_config(name: str, kwargs: QueryParams) -> Response:
    """API: accepts keyword, section"""
    keyword = kwargs.get("keyword")
    if kwargs.get("section") == "servers":
        keyword = handle_server_api(kwargs)
    elif kwargs.get("section") == "rss":
        keyword = handle_rss_api(kwargs)
    elif kwargs.get("section") == "categories":
        keyword = handle_cat_api(kwargs)
    elif kwargs.get("section") == "sorters":
        keyword = handle_sorter_api(kwargs)
    elif kwargs.get("section") == "indexers":
        keyword = handle_indexer_api(kwargs)
    else:
        res = config.set_config(kwargs)
        if not res:
            return report(kwargs, _MSG_NO_SUCH_CONFIG)
    config.save_config()
    data = config.get_dconfig(kwargs.get("section"), keyword)
    return report(kwargs, keyword="config", data=data)


def _api_set_config_default(name: str, kwargs: QueryParams) -> Response:
    """API: Reset requested config variables back to defaults. Currently only for misc-section"""
    for keyword in kwargs.getlist("keyword"):
        item = config.get_config("misc", keyword)
        if item:
            item.set(item.default)
    config.save_config()
    return report(kwargs)


def _api_del_config(name: str, kwargs: QueryParams) -> Response:
    """API: accepts keyword, section"""
    if del_from_section(kwargs):
        return report(
            kwargs,
        )
    else:
        return report(kwargs, _MSG_NOT_IMPLEMENTED)


def _api_queue_delete(value: str, kwargs: QueryParams) -> Response:
    """API: accepts value"""
    if value.lower() == "all":
        removed = sabnzbd.NzbQueue.remove_all(kwargs.get("search"))
        return report(kwargs, keyword="", data={"status": bool(removed), "nzo_ids": removed})
    elif items := clean_comma_separated_list(value):
        delete_all_data = bool_conv(kwargs.get("del_files"))
        removed = sabnzbd.NzbQueue.remove_multiple(items, delete_all_data=delete_all_data)
        return report(kwargs, keyword="", data={"status": bool(removed), "nzo_ids": removed})
    else:
        return report(kwargs, _MSG_NO_VALUE)


def _api_queue_delete_nzf(value: str, kwargs: QueryParams) -> Response:
    """API: accepts value(=nzo_id), value2(=nzf_ids)"""
    nzf_ids = clean_comma_separated_list(kwargs.get("value2"))
    if value and nzf_ids:
        removed = sabnzbd.NzbQueue.remove_nzfs(value, nzf_ids)
        return report(kwargs, keyword="", data={"status": bool(removed), "nzf_ids": removed})
    else:
        return report(kwargs, _MSG_NO_VALUE2)


def _api_queue_rename(value: str, kwargs: QueryParams) -> Response:
    """API: accepts value(=old name), value2(=new name), value3(=password)"""
    value2 = kwargs.get("value2")
    value3 = kwargs.get("value3")
    if value and value2:
        ret = sabnzbd.NzbQueue.change_name(value, value2, value3)
        return report(kwargs, keyword="", data={"status": ret})
    else:
        return report(kwargs, _MSG_NO_VALUE2)


def _api_queue_change_complete_action(value: str, kwargs: QueryParams) -> Response:
    """API: accepts value(=action)"""
    change_queue_complete_action(value)
    return report(kwargs)


def _api_queue_purge(value: str, kwargs: QueryParams) -> Response:
    removed = sabnzbd.NzbQueue.remove_all(kwargs.get("search"))
    return report(kwargs, keyword="", data={"status": bool(removed), "nzo_ids": removed})


def _api_queue_pause(value: str, kwargs: QueryParams) -> Response:
    """API: accepts value(=list of nzo_id)"""
    if items := clean_comma_separated_list(value):
        handled = sabnzbd.NzbQueue.pause_multiple_nzo(items)
    else:
        handled = False
    return report(kwargs, keyword="", data={"status": bool(handled), "nzo_ids": handled})


def _api_queue_resume(value: str, kwargs: QueryParams) -> Response:
    """API: accepts value(=list of nzo_id)"""
    if items := clean_comma_separated_list(value):
        handled = sabnzbd.NzbQueue.resume_multiple_nzo(items)
    else:
        handled = False
    return report(kwargs, keyword="", data={"status": bool(handled), "nzo_ids": handled})


def _api_queue_priority(value: str, kwargs: QueryParams) -> Response:
    """API: accepts value(=nzo_id), value2(=priority)"""
    nzo_ids = clean_comma_separated_list(value)
    priority = kwargs.get("value2")
    if nzo_ids and priority:
        try:
            try:
                priority = int(priority)
            except Exception:
                return report(kwargs, _MSG_INT_VALUE)
            pos = sabnzbd.NzbQueue.set_priority(nzo_ids, priority)
            # Returns the position in the queue, -1 is incorrect job-id
            return report(kwargs, keyword="position", data=pos)
        except Exception:
            return report(kwargs, _MSG_NO_VALUE2)
    else:
        return report(kwargs, _MSG_NO_VALUE2)


def _api_queue_sort(value: str, kwargs: QueryParams) -> Response:
    """API: accepts sort, dir"""
    sort = kwargs.get("sort", "")
    direction = kwargs.get("dir", "")
    if sort:
        sabnzbd.NzbQueue.sort_queue(sort, direction)
        return report(kwargs)
    else:
        return report(kwargs, _MSG_NO_VALUE2)


def _api_queue_default(value: str, kwargs: QueryParams) -> Response:
    """API: accepts sort, dir, start, limit and search terms"""
    start = int_conv(kwargs.get("start"))
    limit = int_conv(kwargs.get("limit"))
    search = kwargs.get("search")
    categories = clean_comma_separated_list(kwargs.get("cat") or kwargs.get("category"))
    priorities = clean_comma_separated_list(kwargs.get("priority"))
    statuses = clean_comma_separated_list(kwargs.get("status"))
    nzo_ids = clean_comma_separated_list(kwargs.get("nzo_ids"))

    if priorities:
        # Make sure it's an integer
        priorities = [int_conv(prio) for prio in priorities]

    return report(
        kwargs,
        keyword="queue",
        data=build_queue(
            start=start,
            limit=limit,
            search=search,
            categories=categories,
            priorities=priorities,
            statuses=statuses,
            nzo_ids=nzo_ids,
        ),
    )


def _api_translate(name: str, kwargs: QueryParams) -> Response:
    """API: accepts value(=acronym)"""
    return report(kwargs, keyword="value", data=T(kwargs.get("value", "")))


def _api_addfile(name: str, kwargs: QueryParams) -> Response:
    """API: accepts name, pp, script, cat, priority, nzbname"""
    # Normal upload will send the nzb in a kw arg called name or nzbfile
    if not name or isinstance(name, str):
        name = kwargs.get("nzbfile", None)
    if hasattr(name, "file") and hasattr(name, "filename") and name.filename:
        # Add the NZB-file
        res, nzo_ids = sabnzbd.nzbparser.add_nzbfile(
            name,
            pp=kwargs.get("pp"),
            script=kwargs.get("script"),
            cat=kwargs.get("cat"),
            priority=kwargs.get("priority"),
            nzbname=kwargs.get("nzbname"),
            password=kwargs.get("password"),
        )
        return report(kwargs, keyword="", data={"status": res is AddNzbFileResult.OK, "nzo_ids": nzo_ids})
    else:
        return report(kwargs, _MSG_NO_VALUE)


def _api_retry(name: str, kwargs: QueryParams) -> Response:
    """API: accepts name, value(=nzo_id), nzbfile(=optional NZB), password (optional)"""
    value = kwargs.get("value")
    # Normal upload will send the nzb in a kw arg called nzbfile
    if name is None or isinstance(name, str):
        name = kwargs.get("nzbfile")
    password = kwargs.get("password")

    if nzo_id := retry_job(value, name, password):
        return report(kwargs, keyword="", data={"status": True, "nzo_id": nzo_id})
    else:
        return report(kwargs, _MSG_NO_ITEM)


def _api_cancel_pp(name: str, kwargs: QueryParams) -> Response:
    """API: accepts name, value(=nzo_ids)"""
    if nzo_ids := clean_comma_separated_list(kwargs.get("value")):
        if sabnzbd.PostProcessor.cancel_pp(nzo_ids):
            return report(kwargs, keyword="", data={"status": True, "nzo_ids": nzo_ids})
    return report(kwargs, _MSG_NO_ITEM)


def _api_addlocalfile(name: str, kwargs: QueryParams) -> Response:
    """API: accepts name, pp, script, cat, priority, nzbname"""
    if name:
        if os.path.exists(name):
            if get_ext(name) in VALID_ARCHIVES + VALID_NZB_FILES:
                res, nzo_ids = sabnzbd.nzbparser.add_nzbfile(
                    name,
                    pp=kwargs.get("pp"),
                    script=kwargs.get("script"),
                    cat=kwargs.get("cat"),
                    priority=kwargs.get("priority"),
                    keep=True,
                    nzbname=kwargs.get("nzbname"),
                    password=kwargs.get("password"),
                )
                return report(kwargs, keyword="", data={"status": res is AddNzbFileResult.OK, "nzo_ids": nzo_ids})
            else:
                logging.info('API-call addlocalfile: "%s" is not a supported file', name)
                return report(kwargs, _MSG_NO_FILE)
        else:
            logging.info('API-call addlocalfile: file "%s" not found', name)
            return report(kwargs, _MSG_NO_PATH)
    else:
        logging.info("API-call addlocalfile: no file name given")
        return report(kwargs, _MSG_NO_VALUE)


def _api_switch(name: str, kwargs: QueryParams) -> Response:
    """API: accepts value(=first id), value2(=second id)"""
    value = kwargs.get("value")
    value2 = kwargs.get("value2")
    if value and value2:
        pos, prio = sabnzbd.NzbQueue.switch(value, value2)
        # Returns the new position and new priority (if different)
        return report(kwargs, keyword="result", data={"position": pos, "priority": prio})
    else:
        return report(kwargs, _MSG_NO_VALUE2)


def _api_change_cat(name: str, kwargs: QueryParams) -> Response:
    """API: accepts value(=nzo_id), value2(=category)"""
    nzo_ids = clean_comma_separated_list(kwargs.get("value"))
    cat = kwargs.get("value2")
    if nzo_ids and cat:
        if is_none(cat):
            cat = None
        result = sabnzbd.NzbQueue.change_cat(nzo_ids, cat)
        return report(kwargs, keyword="status", data=bool(result > 0))
    else:
        return report(kwargs, _MSG_NO_VALUE)


def _api_change_script(name: str, kwargs: QueryParams) -> Response:
    """API: accepts value(=nzo_id), value2(=script)"""
    nzo_ids = clean_comma_separated_list(kwargs.get("value"))
    script = kwargs.get("value2")
    if nzo_ids and script:
        if is_none(script):
            script = None
        result = sabnzbd.NzbQueue.change_script(nzo_ids, script)
        return report(kwargs, keyword="status", data=bool(result > 0))
    else:
        return report(kwargs, _MSG_NO_VALUE)


def _api_change_opts(name: str, kwargs: QueryParams) -> Response:
    """API: accepts value(=nzo_id), value2(=pp)"""
    nzo_ids = clean_comma_separated_list(kwargs.get("value"))
    pp = kwargs.get("value2")
    if nzo_ids and pp and pp.isdigit():
        result = sabnzbd.NzbQueue.change_opts(nzo_ids, int(pp))
        return report(kwargs, keyword="status", data=bool(result > 0))
    return report(kwargs, _MSG_NO_ITEM)


def _api_fullstatus(name: str, kwargs: QueryParams) -> Response:
    """API: full history status"""
    status = build_status(
        calculate_performance=bool_conv(kwargs.get("calculate_performance")),
        skip_dashboard=bool_conv(kwargs.get("skip_dashboard")),
    )
    return report(kwargs, keyword="status", data=status)


def _api_unblock_server(value: str, kwargs: QueryParams) -> Response:
    """Unblock a blocked server"""
    sabnzbd.Downloader.unblock(value)
    return report(kwargs)


def _api_delete_orphan(value: str, kwargs: QueryParams) -> Response:
    """Remove orphaned job"""
    if value:
        download_dir = cfg.download_dir.get_path()
        path = os.path.join(download_dir, value)
        # Only remove paths inside the download folder (prevent path-traversal)
        if same_directory(download_dir, path) == 2:
            logging.info("Removing orphaned job %s", path)
            remove_all(path, recursive=True)
            return report(kwargs)
    return report(kwargs, _MSG_NO_ITEM)


def _api_delete_all_orphan(value: str, kwargs: QueryParams) -> Response:
    """Remove all orphaned jobs"""
    paths = sabnzbd.NzbQueue.scan_jobs(all_jobs=False, action=False)
    for path in paths:
        _api_delete_orphan(path, kwargs)
    return report(kwargs)


def _api_add_orphan(value: str, kwargs: QueryParams):
    """Add orphaned job"""
    if value:
        download_dir = cfg.download_dir.get_path()
        path = os.path.join(download_dir, value)
        # Only re-add paths inside the download folder (prevent path-traversal)
        if same_directory(download_dir, path) == 2:
            logging.info("Re-adding orphaned job %s", path)
            sabnzbd.NzbQueue.repair_job(path, None, None)
            return report(kwargs)
    return report(kwargs, _MSG_NO_ITEM)


def _api_add_all_orphan(value: str, kwargs: QueryParams) -> Response:
    """Add all orphaned jobs"""
    paths = sabnzbd.NzbQueue.scan_jobs(all_jobs=False, action=False)
    for path in paths:
        _api_add_orphan(path, kwargs)
    return report(kwargs)


def _api_history_delete(value: str, kwargs: QueryParams) -> Response:
    """API: accepts value(=nzo_id or special), search, archive, del_files"""
    search = kwargs.get("search")
    archive = True

    # Only skip archive if specifically requested
    if kwargs.get("archive") == "0" or cfg.disable_archive():
        archive = False

    special = value.lower()
    del_files = bool_conv(kwargs.get("del_files"))
    if special in ("all", "failed", "completed"):
        with sabnzbd.db_pool.connection() as history_db:
            if special in ("all", "failed"):
                if del_files:
                    del_job_files(history_db.get_failed_paths(search))
                if archive:
                    history_db.archive_with_status(Status.FAILED, search)
                else:
                    history_db.remove_with_status(Status.FAILED, search)
            if special in ("all", "completed"):
                if archive:
                    history_db.archive_with_status(Status.COMPLETED, search)
                else:
                    history_db.remove_with_status(Status.COMPLETED, search)
        history_updated()
        return report(kwargs)
    elif value:
        with sabnzbd.db_pool.connection() as history_db:
            for job in clean_comma_separated_list(value):
                if sabnzbd.PostProcessor.get_path(job):
                    # This is always a permanent delete, no archiving
                    sabnzbd.PostProcessor.delete(job, del_files=del_files)
                else:
                    if del_files:
                        remove_all(history_db.get_incomplete_path(job), recursive=True)
                    if archive:
                        history_db.archive(job)
                    else:
                        history_db.remove(job)
        history_updated()
        return report(kwargs)
    else:
        return report(kwargs, _MSG_NO_VALUE)


def _api_history_mark_as_completed(value: str, kwargs: QueryParams) -> Response:
    """API: accepts value(=nzo_id)"""
    if value:
        with sabnzbd.db_pool.connection() as history_db:
            for job in clean_comma_separated_list(value):
                # Get incomplete path before marking as completed
                incomplete_path = history_db.get_incomplete_path(job)
                history_db.mark_as_completed(job)

                # Remove incomplete folder if it exists
                if incomplete_path:
                    remove_all(incomplete_path, recursive=True)

        history_updated()
        return report(kwargs)
    else:
        return report(kwargs, _MSG_NO_VALUE)


def _api_history_default(value: str, kwargs: QueryParams) -> Response:
    """API: accepts start, limit, search, failed_only, archive, cat, status, nzo_ids"""
    start = int_conv(kwargs.get("start"))
    limit = int_conv(kwargs.get("limit"))
    last_history_update = int_conv(kwargs.get("last_history_update", 0))
    search = kwargs.get("search")
    categories = clean_comma_separated_list(kwargs.get("cat") or kwargs.get("category"))
    statuses = clean_comma_separated_list(kwargs.get("status"))
    failed_only = bool_conv(kwargs.get("failed_only"))
    nzo_ids = clean_comma_separated_list(kwargs.get("nzo_ids"))

    # Snapshot the counter once to avoid racing with history_updated() calls
    # between the staleness check and the response — if the counter changes
    # mid-request the client would record the newer value but receive stale
    # data, causing it to skip the real update on the next poll.
    current_history_update = sabnzbd.LAST_HISTORY_UPDATE

    # Do we need to send anything?
    if last_history_update == current_history_update:
        return report(kwargs, keyword="history", data=False)

    if failed_only:
        # We ignore any other statuses, having both doesn't make sense
        statuses = [Status.FAILED]

    if not limit:
        limit = cfg.history_limit()

    # Only show archive if specifically requested
    archive = bool(int_conv(kwargs.get("archive")))

    history = {}
    grand, month, week, day = sabnzbd.BPSMeter.get_sums()
    history["total_size"] = to_units(grand)
    history["month_size"] = to_units(month)
    history["week_size"] = to_units(week)
    history["day_size"] = to_units(day)
    history["slots"], history["ppslots"], history["noofslots"] = build_history(
        start=start,
        limit=limit,
        archive=archive,
        search=search,
        categories=categories,
        statuses=statuses,
        nzo_ids=nzo_ids,
    )
    history["last_history_update"] = current_history_update
    history["version"] = sabnzbd.__version__
    return report(kwargs, keyword="history", data=history)


def _api_get_files(name: str, kwargs: QueryParams) -> Response:
    """API: accepts value(=nzo_id)"""
    value = kwargs.get("value")
    if value:
        return report(kwargs, keyword="files", data=build_file_list(value))
    else:
        return report(kwargs, _MSG_NO_VALUE)


def _api_move_nzf_bulk(name: str, kwargs: QueryParams) -> Response:
    """API: accepts name(=top/up/down/bottom), value=(=nzo_id), nzf_ids, size (optional)"""
    nzo_id = kwargs.get("value")
    nzf_ids = clean_comma_separated_list(kwargs.get("nzf_ids"))
    size = int_conv(kwargs.get("size"))

    if nzo_id and nzf_ids and name:
        name = name.lower()
        nzf_moved = False
        if name == "up" and size:
            sabnzbd.NzbQueue.move_nzf_up_bulk(nzo_id, nzf_ids, size)
            nzf_moved = True
        elif name == "top":
            sabnzbd.NzbQueue.move_nzf_top_bulk(nzo_id, nzf_ids)
            nzf_moved = True
        elif name == "down" and size:
            sabnzbd.NzbQueue.move_nzf_down_bulk(nzo_id, nzf_ids, size)
            nzf_moved = True
        elif name == "bottom":
            sabnzbd.NzbQueue.move_nzf_bottom_bulk(nzo_id, nzf_ids)
            nzf_moved = True
        if nzf_moved:
            return report(kwargs, keyword="", data={"status": True, "nzf_ids": nzf_ids})
    return report(kwargs, _MSG_NO_VALUE)


def _api_addurl(name: str, kwargs: QueryParams) -> Response:
    """API: accepts name, output, pp, script, cat, priority, nzbname"""
    pp = kwargs.get("pp")
    script = kwargs.get("script")
    cat = kwargs.get("cat")
    priority = kwargs.get("priority")
    nzbname = kwargs.get("nzbname", "")
    password = kwargs.get("password", "")

    if name:
        # Reporting a list of NZO's, for compatibility with other add-methods
        res, nzo_ids = sabnzbd.urlgrabber.add_url(name, pp, script, cat, priority, nzbname, password)
        return report(kwargs, keyword="", data={"status": res is AddNzbFileResult.OK, "nzo_ids": nzo_ids})
    else:
        logging.info("API-call addurl: no URLs received")
        return report(kwargs, _MSG_NO_VALUE)


def _api_pause(name: str, kwargs: QueryParams) -> Response:
    sabnzbd.Scheduler.plan_resume(0)
    sabnzbd.Downloader.pause()
    return report(kwargs)


def _api_resume(name: str, kwargs: QueryParams) -> Response:
    sabnzbd.Scheduler.plan_resume(0)
    sabnzbd.downloader.unpause_all()
    return report(kwargs)


async def _api_shutdown(name: str, kwargs: QueryParams) -> Response:
    await halt_and_shutdown()
    return report(kwargs)


def _api_warnings(name: str, kwargs: QueryParams) -> Response:
    """API: accepts name, output"""
    if name == "clear":
        return report(kwargs, keyword="warnings", data=sabnzbd.GUIHANDLER.clear())
    elif name == "show":
        return report(kwargs, keyword="warnings", data=sabnzbd.GUIHANDLER.content())
    elif name:
        return report(kwargs, _MSG_NOT_IMPLEMENTED)
    return report(kwargs, keyword="warnings", data=sabnzbd.GUIHANDLER.content())


LOG_JSON_RE = re.compile(
    rb"'(apikey|api|username|password|email_(server|to|from|account|pwd)|host_whitelist)': '(.*?)'", re.I
)
LOG_INI_HIDE_RE = re.compile(
    rb"(apikey|api|user|username|password|email_pwd|email_account|email_to|email_from|pushover_token|pushover_userkey|host_whitelist"
    rb"|apprise_(target_[a-z_]+|urls)|pushbullet_apikey|prowl_apikey|growl_password|growl_server|IPv[4|6] address|Public address IPv[4|6]-only|Local IPv6 address)\s?=.*",
    re.I,
)
LOG_NNTP_AUTH_RE = re.compile(rb"(authinfo (?:user|pass)) [^\\'\'\r\n]+", re.I)
LOG_HASH_RE = re.compile(rb"([a-zA-Z\d]{25})", re.I)
LOG_REMOTE_LABEL_RE = re.compile(
    rb"(?P<ip>\[[A-Fa-f0-9:.]+]|(?:\d{1,3}\.){3}\d{1,3}|(?:[A-Fa-f0-9:]+:+)+[A-Fa-f0-9.]+)"
    rb"(?::(?P<port>\d+))?"
    rb"(?:\s+\(X-Forwarded-For:\s*(?P<xff>[^)]+)\))?"
    rb"(?:\s+\(via\s+(?P<via>[^)]+)\))?"
    rb"\s+\[(?P<ua>[^]]+)]"
)


def keep_local_address(value: bytes) -> bytes:
    """Keep an address that is loopback or on the local network, replace any other. Square
    brackets around an IPv6 address are part of the label and are kept."""
    address = value.decode().strip("[]")
    if address and (is_loopback_addr(address) or is_lan_addr(address)):
        return value
    return b"<REMOVED>"


def remote_label_replacement(m: re.Match[bytes]) -> bytes:
    """Apply regex substitutions to remote labels, allows local IP addresses"""
    label = keep_local_address(m.group("ip"))
    if port := m.group("port"):
        label += b":" + port
    if m.group("xff"):
        xff = [keep_local_address(xff_ip.encode()) for xff_ip in m.group("xff").decode().split(", ")]
        label += b" (X-Forwarded-For: %s)" % b", ".join(xff)
    if via := m.group("via"):
        label += b" (via %s)" % keep_local_address(via)
    return label + b" [%s]" % m.group("ua")


def sanitize_line(line: bytes, cur_user_bytes: Optional[bytes] = None) -> bytes:
    """Apply regex substitutions to a single line to remove sensitive data"""
    line = LOG_JSON_RE.sub(b"'\\1': '<REMOVED>'", line)
    line = LOG_INI_HIDE_RE.sub(b"\\1 = <REMOVED>", line)
    line = LOG_NNTP_AUTH_RE.sub(b"\\1 <REMOVED>", line)
    line = LOG_HASH_RE.sub(b"<HASH>", line)
    line = LOG_REMOTE_LABEL_RE.sub(remote_label_replacement, line)
    if cur_user_bytes:
        line = line.replace(cur_user_bytes, b"<USERNAME>")
    return line


def build_log_response() -> StreamingResponse:
    """Fetch the INI and the log-data and add a message at the top"""

    def _generate_log():
        # Build header with version and environment info
        header = "--------------------------------\n"
        header += f"SABnzbd version: {sabnzbd.__version__}\n"
        header += f"Commit: {sabnzbd.__baseline__}\n"
        header += f"Python-version: {sys.version}\n"
        header += f"Platform: {get_platform_description()}\n"
        header += "--------------------------------\n\n"
        header += "The log includes a copy of your sabnzbd.ini with\nall usernames, passwords and API-keys removed."
        header += "\n\n--------------------------------\n"
        yield header.encode("utf-8")

        # Try to replace the username
        cur_user_bytes = None
        try:
            if cur_user := getpass.getuser():
                cur_user_bytes = utob(cur_user)
        except Exception:
            cur_user_bytes = None

        # Stream log file line by line
        if sabnzbd.LOGFILE and os.path.exists(sabnzbd.LOGFILE):
            with open(sabnzbd.LOGFILE, "rb") as f:
                for line in f:
                    yield sanitize_line(line, cur_user_bytes)
        else:
            yield b"\nFile log disabled or not found.\n\n"

        # Stream config file line by line
        with open(config.get_filename(), "rb") as f:
            for line in f:
                yield sanitize_line(line, cur_user_bytes)

    return StreamingResponse(
        _generate_log(),
        media_type="application/x-download;charset=utf-8",
        headers={"Content-Disposition": 'attachment;filename="sabnzbd.log"', "Cache-Control": "no-store"},
    )


def _api_showlog(name: str, kwargs: QueryParams) -> StreamingResponse:
    return build_log_response()


def _api_scriptlog(name: str, kwargs: QueryParams) -> Response:
    """API: accepts value(=nzo_id), returns the output of the post-processing script as plain text"""
    if value := kwargs.get("value"):
        with sabnzbd.db_pool.connection() as history_db:
            return PlainTextResponse(history_db.get_script_log(value))
    return report(kwargs, _MSG_NO_VALUE)


def _api_sessions(name: str, kwargs: QueryParams) -> Response:
    """API: list the active web-UI login sessions"""
    return report(kwargs, keyword="sessions", data=sabnzbd.SessionStore.public_list())


def _api_sessions_delete(name: str, kwargs: QueryParams) -> Response:
    """API: revoke a single session, accepts value(=session id)"""
    session_id = kwargs.get("value")
    if not session_id:
        return report(kwargs, _MSG_NO_VALUE)
    if not sabnzbd.SessionStore.delete_by_id(session_id):
        return report(kwargs, _MSG_NO_ITEM)
    return report(kwargs)


def _api_sessions_delete_all(name: str, kwargs: QueryParams) -> Response:
    """API: revoke every session, the caller's own included"""
    sabnzbd.SessionStore.delete_all()
    return report(kwargs)


def _api_get_cats(name: str, kwargs: QueryParams) -> Response:
    return report(kwargs, keyword="categories", data=list_cats(False))


def _api_get_scripts(name: str, kwargs: QueryParams) -> Response:
    return report(kwargs, keyword="scripts", data=list_scripts())


def _api_version(name: str, kwargs: QueryParams) -> Response:
    return report(kwargs, keyword="version", data=sabnzbd.__version__)


def _api_auth(name: str, kwargs: QueryParams) -> Response:
    key = kwargs.get("key", "")
    if not key:
        auth = "apikey"
    else:
        auth = "badkey"
        if key == cfg.nzb_key():
            auth = "nzbkey"
        if key == cfg.api_key():
            auth = "apikey"
    return report(kwargs, keyword="auth", data=auth)


async def _api_restart(name: str, kwargs: QueryParams) -> Response:
    logging.info("Restart requested by API")
    return _restart_response(kwargs)


async def _api_restart_repair(name: str, kwargs: QueryParams) -> Response:
    logging.info("Queue repair requested by API")
    request_repair()
    return _restart_response(kwargs)


def _restart_response(kwargs: QueryParams) -> Response:
    """Reply to a restart request, then restart once the reply has been sent.

    Stop accepting new connections up-front so a client that receives the reply
    cannot reconnect to this soon-to-be-replaced process, and defer the actual
    re-exec to a background task that runs after the response is flushed. Together
    these replace the old blind one-second delay before triggering the restart.

    Must be called from an async handler (event-loop thread) so closing the
    listening sockets is safe."""
    if sabnzbd.WEB_SERVER:
        sabnzbd.WEB_SERVER.stop_accepting_connections()
    response = report(kwargs)
    response.background = BackgroundTask(sabnzbd.trigger_restart)
    return response


def _api_disconnect(name: str, kwargs: QueryParams) -> Response:
    sabnzbd.Downloader.disconnect()
    return report(kwargs)


def _api_eval_sort(name: str, kwargs: QueryParams) -> Response:
    """API: evaluate sorting expression"""
    sort_string = kwargs.get("sort_string", "")
    job_name = kwargs.get("job_name", "")
    multipart_label = kwargs.get("multipart_label", "")
    path = sabnzbd.sorting.eval_sort(sort_string, job_name, multipart_label)
    if path is None:
        return report(kwargs, _MSG_NOT_IMPLEMENTED)
    else:
        return report(kwargs, keyword="result", data=path)


def _api_watched_now(name: str, kwargs: QueryParams) -> Response:
    sabnzbd.DirScanner.scan()
    return report(kwargs)


def _api_resume_pp(name: str, kwargs: QueryParams) -> Response:
    sabnzbd.PostProcessor.resume()
    return report(kwargs)


def _api_pause_pp(name: str, kwargs: QueryParams) -> Response:
    sabnzbd.PostProcessor.pause()
    return report(kwargs)


def _api_rss_now(name: str, kwargs: QueryParams) -> Response:
    # Run RSS scan async, because it can take a long time
    sabnzbd.Scheduler.force_rss()
    return report(kwargs)


async def _api_nzbsearch(name: str, kwargs: QueryParams) -> Response:
    """API: search the configured newznab indexers (fans out concurrently).
    Params: search, cat"""
    query = kwargs.get("search", "").strip()
    searcher = sabnzbd.nzbsearch.NzbIndexerSearch()
    results, total_available, indexer_status = await searcher.search(
        query,
        category_ids=clean_comma_separated_list(kwargs.get("cat")),
    )
    data = {
        "query": query,
        "results": [
            {
                **asdict(result),
                # UNKNOWN_AGE would otherwise render as a nonsense multi-thousand-day age
                "age": "" if result.age == sabnzbd.nzbsearch.UNKNOWN_AGE else calc_age(result.age, trans=True),
            }
            for result in results
        ],
        "total": len(results),
        "total_available": total_available,
        "indexer_status": indexer_status,
    }
    return report(kwargs, keyword="nzbsearch", data=data)


async def _api_nzbsearch_caps(name: str, kwargs: QueryParams) -> Response:
    """API: return the standard Newznab category tree and configured indexers"""
    searcher = sabnzbd.nzbsearch.NzbIndexerSearch()
    data = {
        "categories": await searcher.category_tree(),
        "indexers": config.get_ordered_indexers(),
    }
    return report(kwargs, keyword="nzbsearch", data=data)


def _nzbsearch_atimto_indexer():
    """The first enabled Atimto indexer, or None.

    Grab, detail and similar all need one; the search itself already fans
    out across every indexer, so only these targeted calls pick one.
    """
    for conf in config.get_indexers().values():
        if conf.enable() and conf.kind() == "atimto":
            return sabnzbd.nzbsearch.indexer_from_config(conf)
    return None


async def _api_nzbsearch_grab(name: str, kwargs: QueryParams) -> Response:
    """API: grab a search result into the queue (concept B3).

    Atimto rows (``filegroup``) get an NZB built server-side
    (thread_files + msgid_batch) and are queued; Newznab rows (``url``)
    go through the urlgrabber, exactly like mode=addurl - so the apikey
    never reaches the browser. Extra params: query (the Atimto search
    text, stored with the job) and password; the standard add parameters
    (pp, script, cat, priority, nzbname) apply to both.
    """
    pp = kwargs.get("pp")
    script = kwargs.get("script")
    cat = kwargs.get("cat")
    priority = kwargs.get("priority")
    nzbname = kwargs.get("nzbname", "")
    password = kwargs.get("password", "")

    filegroup = int_conv(kwargs.get("filegroup"))
    url = (kwargs.get("url") or "").strip()
    raw_files = kwargs.get("files")
    if raw_files is None:
        selected_files = None
    else:
        selected_files = [int_conv(item) for item in clean_comma_separated_list(raw_files) if int_conv(item)]
        if not selected_files:
            # An explicit but empty selection is a client bug: grabbing
            # "everything" instead would silently turn a probe into GBs.
            return report(kwargs, error=T("The files parameter selected no known file."))

    if filegroup:
        indexer = _nzbsearch_atimto_indexer()
        if indexer is None:
            return report(kwargs, error=T("No Atimto indexer is enabled."))
        try:
            nzb_content, nzb_filename = await run_in_threadpool(indexer.build_nzb, filegroup, selected_files)
        except Exception as error:
            logging.warning("Atimto grab of filegroup %s failed: %s", filegroup, error)
            return report(kwargs, error=str(error))
        if not nzbname:
            # The built NZB carries the release title in its header comment;
            # use it instead of the random temp-file name.
            title_match = re.search(r"<!-- Atimto thread \d+: (.*) -->", nzb_content[:500])
            nzbname = title_match.group(1).strip() if title_match else ""
        fd, nzb_path = tempfile.mkstemp(suffix=".nzb", prefix="sabnzbd-atimto-")
        try:
            with os.fdopen(fd, "wb") as nzb_file:
                nzb_file.write(nzb_content)
        except OSError:
            os.remove(nzb_path)
            return report(kwargs, error=T("Cannot create a temp file for the NZB."))
        nzo_info = {"atimto_filegroup_id": filegroup, "atimto_query": kwargs.get("query", "")}
        if password:
            nzo_info["password"] = password
        try:
            res, nzo_ids = await run_in_threadpool(
                sabnzbd.nzbparser.add_nzbfile,
                nzb_path,
                pp=pp,
                script=script,
                cat=cat,
                priority=priority,
                nzbname=nzbname or nzb_filename.removesuffix(".nzb"),
                nzo_info=nzo_info,
                url=url or None,
                keep=False,
                password=password or None,
            )
        except Exception as error:
            logging.warning("add_nzbfile of the Atimto grab failed: %s", error)
            res, nzo_ids = AddNzbFileResult.ERROR, []
        if res is not AddNzbFileResult.OK and os.path.exists(nzb_path):
            os.remove(nzb_path)  # keep=False only cleans up on success
        return report(kwargs, keyword="", data={"status": res is AddNzbFileResult.OK, "nzo_ids": nzo_ids})

    if url:
        res, nzo_ids = sabnzbd.urlgrabber.add_url(url, pp, script, cat, priority, nzbname, password)
        return report(kwargs, keyword="", data={"status": res is AddNzbFileResult.OK, "nzo_ids": nzo_ids})

    return report(kwargs, _MSG_NO_VALUE)


async def _api_nzbsearch_detail(name: str, kwargs: QueryParams) -> Response:
    """API: release detail for the detail area (file list, NFO, comments).

    Params: filegroup; hints=1 adds the password candidates found in the
    release's NFO and comments (concept E3).
    """
    filegroup = int_conv(kwargs.get("filegroup") or name)
    indexer = _nzbsearch_atimto_indexer()
    if not filegroup:
        return report(kwargs, _MSG_NO_VALUE)
    if indexer is None:
        return report(kwargs, error=T("No Atimto indexer is enabled."))
    try:
        data = await run_in_threadpool(indexer.detail, filegroup)
        if kwargs.get("hints"):
            # The NFO and comments are already in ``data`` - extracting the
            # hints from them saves two RPC round trips per detail click.
            data["password_hints"] = indexer.hints_from_detail(data)
    except Exception as error:
        logging.warning("Atimto detail of filegroup %s failed: %s", filegroup, error)
        return report(kwargs, error=str(error))
    return report(kwargs, keyword="nzbsearch", data=data)


async def _api_nzbsearch_similar(name: str, kwargs: QueryParams) -> Response:
    """API: similar releases (loaded lazily when the detail area opens)."""
    filegroup = int_conv(kwargs.get("filegroup") or name)
    indexer = _nzbsearch_atimto_indexer()
    if not filegroup:
        return report(kwargs, _MSG_NO_VALUE)
    if indexer is None:
        return report(kwargs, error=T("No Atimto indexer is enabled."))
    try:
        data = await run_in_threadpool(indexer.similar, filegroup)
    except Exception as error:
        logging.warning("Atimto similar of filegroup %s failed: %s", filegroup, error)
        return report(kwargs, error=str(error))
    return report(kwargs, keyword="nzbsearch", data=data)


def _api_nzbsearch_grabbed(name: str, kwargs: QueryParams) -> Response:
    """API: which Atimto releases are already grabbed ("Schon geladen am ...").

    Queue and post-processing carry the filegroup id in nzo_info; history
    carries it inside url_info as compact JSON (no DB migration).
    """
    queued = [filegroup_id for filegroup_id, _nzo in sabnzbd.NzbQueue.atimto_jobs()]
    history = []
    with sabnzbd.db_pool.connection() as history_db:
        if history_db.execute(
            "SELECT url_info FROM history WHERE url_info LIKE ? ORDER BY completed DESC", ("%atimto_gid%",)
        ):
            for row in history_db.cursor:
                try:
                    info = json.loads(row["url_info"])
                except ValueError:
                    continue
                if isinstance(info, dict) and info.get("atimto_gid"):
                    history.append(info["atimto_gid"])
    return report(kwargs, keyword="nzbsearch", data={"queued": queued, "history": history})


def _api_nzbsearch_passwords(name: str, kwargs: QueryParams) -> Response:
    """API: the saved (verified) passwords, most recently used first.

    ``delete=<password>`` removes one entry; the UI manages the single list
    from keyring + legacy password file (concept E4).
    """
    from sabnzbd.keyring import KEYRING, saved_passwords

    if delete := kwargs.get("delete"):
        KEYRING.delete(delete)
    return report(kwargs, keyword="nzbsearch", data=saved_passwords())


def _nzbsearch_saved_response(kwargs: QueryParams) -> Response:
    """Every saved-search call answers with the full list, so the UI never
    has to refetch separately (journey H)."""
    from sabnzbd.savedsearches import SAVED_SEARCHES

    return report(kwargs, keyword="nzbsearch", data=SAVED_SEARCHES.entries())


def _api_nzbsearch_saved_list(name: str, kwargs: QueryParams) -> Response:
    """API: list the saved searches."""
    return _nzbsearch_saved_response(kwargs)


def _api_nzbsearch_save(name: str, kwargs: QueryParams) -> Response:
    """API: save (or replace - titles are unique) one saved search."""
    from sabnzbd.savedsearches import SAVED_SEARCHES

    SAVED_SEARCHES.save(
        kwargs.get("title", ""),
        kwargs.get("query", ""),
        media=kwargs.get("media", ""),
        min_size=kwargs.get("min_size", ""),
        max_age=kwargs.get("max_age", ""),
        hide_erotic=kwargs.get("hide_erotic", "1") != "0",
        notify=kwargs.get("notify", "0") == "1",
    )
    return _nzbsearch_saved_response(kwargs)


def _api_nzbsearch_delete_saved(name: str, kwargs: QueryParams) -> Response:
    """API: delete one saved search by title."""
    from sabnzbd.savedsearches import SAVED_SEARCHES

    SAVED_SEARCHES.delete(kwargs.get("title", ""))
    return _nzbsearch_saved_response(kwargs)


def _api_nzbsearch_rename_saved(name: str, kwargs: QueryParams) -> Response:
    """API: rename one saved search (title + new_title)."""
    from sabnzbd.savedsearches import SAVED_SEARCHES

    SAVED_SEARCHES.rename(kwargs.get("title", ""), kwargs.get("new_title", ""))
    return _nzbsearch_saved_response(kwargs)


def _api_nzbsearch_seen(name: str, kwargs: QueryParams) -> Response:
    """API: record the filegroup ids the user has seen; restarts the
    new-hits counter from what the user actually saw (concept H)."""
    from sabnzbd.savedsearches import SAVED_SEARCHES

    SAVED_SEARCHES.mark_seen(kwargs.get("title", ""), clean_comma_separated_list(kwargs.get("value", "")))
    return _nzbsearch_saved_response(kwargs)


def _api_retry_all(name: str, kwargs: QueryParams) -> Response:
    """API: Retry all failed items in History"""
    with sabnzbd.db_pool.connection() as history_db:
        retryable_jobs = history_db.get_retryable_jobs()
    nzo_ids = [retry_job(job["nzo_id"]) for job in retryable_jobs]
    return report(kwargs, keyword="status", data=nzo_ids)


def _api_reset_quota(name: str, kwargs: QueryParams) -> Response:
    """Reset quota left"""
    sabnzbd.BPSMeter.reset_quota(force=True)
    return report(kwargs)


def _api_test_email(name: str, kwargs: QueryParams) -> Response:
    """API: send a test email, return result"""
    logging.info("Sending test email")
    pack = {"download": ["action 1", "action 2"], "unpack": ["action 1", "action 2"]}
    res = sabnzbd.emailer.endjob(
        "I had a d\xe8ja vu",
        "unknown",
        True,
        os.path.normpath(os.path.join(cfg.complete_dir.get_path(), "/unknown/I had a d\xe8ja vu")),
        123 * MEBI,
        None,
        pack,
        "my_script",
        "Line 1\nLine 2\nLine 3\nd\xe8ja vu\n",
        0,
        test=kwargs,
    )
    if res == T("Email succeeded"):
        return report(kwargs)
    return report(kwargs, error=res)


def _api_test_windows(name: str, kwargs: QueryParams) -> Response:
    """API: send a test to Windows, return result"""
    logging.info("Sending test notification")
    res = sabnzbd.notifier.send_windows("SABnzbd", T("Test Notification"), "other")
    return report(kwargs, error=res)


def _api_test_notif(name: str, kwargs: QueryParams) -> Response:
    """API: send a test to Notification Center, return result"""
    logging.info("Sending test notification")
    res = sabnzbd.notifier.send_notification_center("SABnzbd", T("Test Notification"), "other")
    return report(kwargs, error=res)


def _api_test_osd(name: str, kwargs: QueryParams) -> Response:
    """API: send a test OSD notification, return result"""
    logging.info("Sending OSD notification")
    res = sabnzbd.notifier.send_notify_osd("SABnzbd", T("Test Notification"))
    return report(kwargs, error=res)


def _api_test_prowl(name: str, kwargs: QueryParams) -> Response:
    """API: send a test Prowl notification, return result"""
    logging.info("Sending Prowl notification")
    res = sabnzbd.notifier.send_prowl("SABnzbd", T("Test Notification"), "other", force=True, test=kwargs)
    return report(kwargs, error=res)


def _api_test_pushover(name: str, kwargs: QueryParams) -> Response:
    """API: send a test Pushover notification, return result"""
    logging.info("Sending Pushover notification")
    res = sabnzbd.notifier.send_pushover("SABnzbd", T("Test Notification"), "other", force=True, test=kwargs)
    return report(kwargs, error=res)


def _api_test_pushbullet(name: str, kwargs: QueryParams) -> Response:
    """API: send a test Pushbullet notification, return result"""
    logging.info("Sending Pushbullet notification")
    res = sabnzbd.notifier.send_pushbullet("SABnzbd", T("Test Notification"), "other", force=True, test=kwargs)
    return report(kwargs, error=res)


def _api_test_apprise(name: str, kwargs: QueryParams) -> Response:
    """API: send a test Apprise notification, return result"""
    logging.info("Sending Apprise notification")
    res = sabnzbd.notifier.send_apprise("SABnzbd", T("Test Notification"), "other", force=True, test=kwargs)
    return report(kwargs, error=res)


def _api_test_nscript(name: str, kwargs: QueryParams) -> Response:
    """API: execute a test notification script, return result"""
    logging.info("Executing notification script")
    res = sabnzbd.notifier.send_nscript("SABnzbd", T("Test Notification"), "other", force=True, test=kwargs)
    return report(kwargs, error=res)


def _api_undefined(name: str, kwargs: QueryParams) -> Response:
    return report(kwargs, _MSG_NOT_IMPLEMENTED)


def _api_browse(name: str, kwargs: QueryParams) -> Response:
    """Return tree of local path"""
    compact = bool_conv(kwargs.get("compact"))
    show_files = bool_conv(kwargs.get("show_files"))
    show_hidden = bool_conv(kwargs.get("show_hidden_folders"))

    if compact:
        # Used for typeahead
        paths = []
        for entry in pathbrowser(os.path.dirname(name), show_hidden, show_files):
            if "path" in entry:
                paths.append(entry["path"])
    else:
        paths = pathbrowser(name, show_hidden, show_files)
    return report(kwargs, keyword="paths", data=paths)


def _api_config_speedlimit(value: str, kwargs: QueryParams) -> Response:
    """API: accepts value(=speed)"""
    sabnzbd.Downloader.limit_speed(value or "0")
    return report(kwargs)


def _api_config_set_pause(value: str, kwargs: QueryParams) -> Response:
    """API: accepts value(=pause interval)"""
    sabnzbd.Scheduler.plan_resume(int_conv(value))
    return report(kwargs)


def _api_config_set_apikey(value: str, kwargs: QueryParams) -> Response:
    cfg.api_key.set(config.create_api_key())
    config.save_config()
    return report(kwargs, keyword="apikey", data=cfg.api_key())


def _api_config_set_nzbkey(value: str, kwargs: QueryParams) -> Response:
    cfg.nzb_key.set(config.create_api_key())
    config.save_config()
    return report(kwargs, keyword="nzbkey", data=cfg.nzb_key())


def _api_config_regenerate_certs(value: str, kwargs: QueryParams) -> Response:
    # Make sure we only over-write default locations
    result = False
    if (
        sabnzbd.cfg.https_cert() is sabnzbd.cfg.https_cert.default
        and sabnzbd.cfg.https_key() is sabnzbd.cfg.https_key.default
    ):
        https_cert = sabnzbd.cfg.https_cert.get_path()
        https_key = sabnzbd.cfg.https_key.get_path()
        result = create_https_certificates(https_cert, https_key)
        sabnzbd.RESTART_REQ = True
    return report(kwargs, data=result)


def _api_config_test_server(value: str, kwargs: QueryParams) -> Response:
    """API: accepts server-params"""
    result, msg = test_nntp_server_dict(kwargs)
    return report(kwargs, data={"result": result, "message": msg})


def _api_config_test_indexer(value: str, kwargs: QueryParams) -> Response:
    """API: test an indexer with the current form values."""
    indexer_name = kwargs.get("indexer", "")
    host = kwargs.get("host", "").strip()
    api_key = kwargs.get("api_key", "")
    conf = config.get_config("indexers", indexer_name)
    kind = kwargs.get("kind") or (conf.kind() if conf else "newznab")
    if "*" in api_key and not api_key.strip("*"):
        api_key = conf.api_key() if conf else ""
    api_path = conf.api_path() if conf else "/api"
    app_vers = kwargs.get("app_vers")
    if app_vers is None:
        app_vers = conf.app_vers() if conf else ""
    if not host:
        return report(kwargs, data={"result": False, "message": T("Indexer URL is not set.")})
    try:
        sabnzbd.nzbsearch.indexer_from_values(indexer_name, kind, host, api_path, api_key, app_vers).test()
        return report(kwargs, data={"result": True, "message": T("Connected")})
    except sabnzbd.nzbsearch.IndexerError as error:
        return report(kwargs, data={"result": False, "message": str(error)})


def _api_config_create_backup(value: str, kwargs: QueryParams) -> Response:
    backup_file = config.create_config_backup()
    return report(kwargs, data={"result": bool(backup_file), "message": backup_file})


def _api_config_purge_log_files(value: str, kwargs: QueryParams) -> Response:
    purge_log_files()
    return report(kwargs)


def _api_config_undefined(value: str, kwargs: QueryParams) -> Response:
    return report(kwargs, _MSG_NOT_IMPLEMENTED)


def _api_server_stats(name: str, kwargs: QueryParams) -> Response:
    sum_t, sum_m, sum_w, sum_d = sabnzbd.BPSMeter.get_sums()
    stats = {"total": sum_t, "month": sum_m, "week": sum_w, "day": sum_d, "servers": {}}

    for svr in config.get_servers():
        t, m, w, d, daily, articles_tried, articles_failed = sabnzbd.BPSMeter.amounts(svr)
        stats["servers"][svr] = {
            "total": t,
            "month": m,
            "week": w,
            "day": d,
            "daily": daily,
            "articles_tried": articles_tried,
            "articles_failed": articles_failed,
        }

    return report(kwargs, keyword="", data=stats)


def _api_gc_stats(name: str, kwargs: QueryParams) -> Response:
    """Function only intended for internal testing of the memory handling"""
    # Collect before we check
    gc.collect()
    # We cannot create any lists/dicts, as they would create a reference
    return report(kwargs, data=[str(obj) for obj in gc.get_objects() if isinstance(obj, TryList)])


##############################################################################
# Fallback for an unrecognised mode. The level matches the most restrictive access,
# so an unknown call can never be dispatched on looser terms than a known one.
_API_UNDEFINED = ApiEntry(_api_undefined, 4)

# Every api-call, keyed on (mode, name). Calls that route on mode alone use an empty
# name, which also catches an unrecognised name for that mode.
_api_table: ApiHandlerTable = {
    ("server_stats", ""): ApiEntry(_api_server_stats, 2),
    ("get_config", ""): ApiEntry(_api_get_config, 3),
    ("set_config", ""): ApiEntry(_api_set_config, 3, config_locked=True),
    ("set_config_default", ""): ApiEntry(_api_set_config_default, 3, config_locked=True),
    ("del_config", ""): ApiEntry(_api_del_config, 3, config_locked=True),
    ("translate", ""): ApiEntry(_api_translate, 2),
    ("addfile", ""): ApiEntry(_api_addfile, 1),
    ("retry", ""): ApiEntry(_api_retry, 2),
    ("cancel_pp", ""): ApiEntry(_api_cancel_pp, 2),
    ("addlocalfile", ""): ApiEntry(_api_addlocalfile, 1),
    ("switch", ""): ApiEntry(_api_switch, 2),
    ("change_cat", ""): ApiEntry(_api_change_cat, 2),
    ("change_script", ""): ApiEntry(_api_change_script, 2),
    ("change_opts", ""): ApiEntry(_api_change_opts, 2),
    ("fullstatus", ""): ApiEntry(_api_fullstatus, 2),
    ("get_files", ""): ApiEntry(_api_get_files, 2),
    ("move_nzf_bulk", ""): ApiEntry(_api_move_nzf_bulk, 2),
    ("addurl", ""): ApiEntry(_api_addurl, 1),
    ("pause", ""): ApiEntry(_api_pause, 2),
    ("resume", ""): ApiEntry(_api_resume, 2),
    ("shutdown", ""): ApiEntry(_api_shutdown, 3),
    ("warnings", ""): ApiEntry(_api_warnings, 2),
    ("showlog", ""): ApiEntry(_api_showlog, 3),
    ("scriptlog", ""): ApiEntry(_api_scriptlog, 2),
    ("sessions", ""): ApiEntry(_api_sessions, 3),
    ("sessions", "delete"): ApiEntry(_api_sessions_delete, 3),
    ("sessions", "delete_all"): ApiEntry(_api_sessions_delete_all, 3),
    ("get_cats", ""): ApiEntry(_api_get_cats, 2),
    ("get_scripts", ""): ApiEntry(_api_get_scripts, 2),
    ("version", ""): ApiEntry(_api_version, 1),
    ("auth", ""): ApiEntry(_api_auth, 1),
    ("restart", ""): ApiEntry(_api_restart, 3),
    ("restart_repair", ""): ApiEntry(_api_restart_repair, 3),
    ("disconnect", ""): ApiEntry(_api_disconnect, 2),
    ("gc_stats", ""): ApiEntry(_api_gc_stats, 3),
    ("eval_sort", ""): ApiEntry(_api_eval_sort, 3),
    ("watched_now", ""): ApiEntry(_api_watched_now, 2),
    ("resume_pp", ""): ApiEntry(_api_resume_pp, 2),
    ("pause_pp", ""): ApiEntry(_api_pause_pp, 2),
    ("rss_now", ""): ApiEntry(_api_rss_now, 2),
    # mode=nzbsearch
    ("nzbsearch", ""): ApiEntry(_api_nzbsearch, 3),  # Level 3: results carry the indexer's apikey
    ("nzbsearch", "caps"): ApiEntry(_api_nzbsearch_caps, 2),
    ("nzbsearch", "grab"): ApiEntry(_api_nzbsearch_grab, 2),
    ("nzbsearch", "detail"): ApiEntry(_api_nzbsearch_detail, 2),
    ("nzbsearch", "similar"): ApiEntry(_api_nzbsearch_similar, 2),
    ("nzbsearch", "grabbed"): ApiEntry(_api_nzbsearch_grabbed, 2),
    ("nzbsearch", "passwords"): ApiEntry(_api_nzbsearch_passwords, 3),  # passwords: protect
    ("nzbsearch", "saved"): ApiEntry(_api_nzbsearch_saved_list, 2),
    ("nzbsearch", "save"): ApiEntry(_api_nzbsearch_save, 2),
    ("nzbsearch", "delete_saved"): ApiEntry(_api_nzbsearch_delete_saved, 2),
    ("nzbsearch", "rename_saved"): ApiEntry(_api_nzbsearch_rename_saved, 2),
    ("nzbsearch", "seen"): ApiEntry(_api_nzbsearch_seen, 2),
    ("browse", ""): ApiEntry(_api_browse, 3),
    ("retry_all", ""): ApiEntry(_api_retry_all, 2),
    ("reset_quota", ""): ApiEntry(_api_reset_quota, 3),
    ("test_email", ""): ApiEntry(_api_test_email, 3),
    ("test_windows", ""): ApiEntry(_api_test_windows, 3),
    ("test_notif", ""): ApiEntry(_api_test_notif, 3),
    ("test_osd", ""): ApiEntry(_api_test_osd, 3),
    ("test_pushover", ""): ApiEntry(_api_test_pushover, 3),
    ("test_pushbullet", ""): ApiEntry(_api_test_pushbullet, 3),
    ("test_apprise", ""): ApiEntry(_api_test_apprise, 3),
    ("test_prowl", ""): ApiEntry(_api_test_prowl, 3),
    ("test_nscript", ""): ApiEntry(_api_test_nscript, 3),
    # mode=queue
    ("queue", ""): ApiEntry(_api_queue_default, 2),
    ("queue", "delete"): ApiEntry(_api_queue_delete, 2),
    ("queue", "delete_nzf"): ApiEntry(_api_queue_delete_nzf, 2),
    ("queue", "rename"): ApiEntry(_api_queue_rename, 2),
    ("queue", "change_complete_action"): ApiEntry(_api_queue_change_complete_action, 2),
    ("queue", "purge"): ApiEntry(_api_queue_purge, 2),
    ("queue", "pause"): ApiEntry(_api_queue_pause, 2),
    ("queue", "resume"): ApiEntry(_api_queue_resume, 2),
    ("queue", "priority"): ApiEntry(_api_queue_priority, 2),
    ("queue", "sort"): ApiEntry(_api_queue_sort, 2),
    # mode=history
    ("history", ""): ApiEntry(_api_history_default, 2),
    ("history", "delete"): ApiEntry(_api_history_delete, 2),
    ("history", "mark_as_completed"): ApiEntry(_api_history_mark_as_completed, 2),
    # mode=status
    ("status", ""): ApiEntry(_api_fullstatus, 2),
    ("status", "unblock_server"): ApiEntry(_api_unblock_server, 2),
    ("status", "delete_orphan"): ApiEntry(_api_delete_orphan, 2),
    ("status", "delete_all_orphan"): ApiEntry(_api_delete_all_orphan, 2),
    ("status", "add_orphan"): ApiEntry(_api_add_orphan, 2),
    ("status", "add_all_orphan"): ApiEntry(_api_add_all_orphan, 2),
    # mode=config, all of which are refused while the config is locked
    ("config", ""): ApiEntry(_api_config_undefined, 2, config_locked=True),
    ("config", "speedlimit"): ApiEntry(_api_config_speedlimit, 2, config_locked=True),
    ("config", "set_pause"): ApiEntry(_api_config_set_pause, 2, config_locked=True),
    ("config", "set_apikey"): ApiEntry(_api_config_set_apikey, 3, config_locked=True),
    ("config", "set_nzbkey"): ApiEntry(_api_config_set_nzbkey, 3, config_locked=True),
    ("config", "regenerate_certs"): ApiEntry(_api_config_regenerate_certs, 3, config_locked=True),
    ("config", "test_server"): ApiEntry(_api_config_test_server, 3, config_locked=True),
    ("config", "test_indexer"): ApiEntry(_api_config_test_indexer, 3, config_locked=True),
    ("config", "create_backup"): ApiEntry(_api_config_create_backup, 3, config_locked=True),
    ("config", "purge_log_files"): ApiEntry(_api_config_purge_log_files, 3, config_locked=True),
}


def api_level(mode: str, name: str) -> int:
    """Return access level required for this API call"""
    return _api_lookup(mode, name)[0].access_level


def report(
    kwargs: QueryParams,
    error: Optional[str] = None,
    keyword: str = "value",
    data: Optional[Any] = None,
) -> Response:
    """Report message in json, xml or plain text
    If error is set, only a status/error report is made.
    If no error and no data, only a status report is made.
    Else, a data report is made (optional 'keyword' for outer XML section).
    """
    if kwargs.get("output") == "xml":
        if not keyword:
            # xml always needs an outer keyword, even when json doesn't
            keyword = "result"
        content = "text/xml"
        xmlmaker = XmlOutputFactory()
        if error:
            status_str = xmlmaker.run("result", {"status": False, "error": error})
        elif data is None:
            status_str = xmlmaker.run("result", {"status": True})
        else:
            status_str = xmlmaker.run(keyword, data)
        response = '<?xml version="1.0" encoding="UTF-8" ?>\n%s\n' % status_str
    else:
        content = "application/json; charset=utf-8"
        if error:
            info = {"status": False, "error": error}
        elif data is None:
            info = {"status": True}
        else:
            if hasattr(data, "__iter__") and not keyword:
                info = data
            else:
                info = {keyword: data}

        response = json.dumps(info)

    # No-store: API responses must never be cached, by browsers or intermediaries.
    # Pragma is kept only for ancient HTTP/1.0 proxies; Cache-Control is what
    # modern clients actually honor (Pragma is not a defined response header).
    return Response(
        response,
        media_type=content,
        headers={
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "Access-Control-Allow-Origin": "*",
        },
    )


class XmlOutputFactory:
    """Recursive xml string maker. Feed it a mixed tuple/dict/item object and will output into an xml string
    Current limitations:
        In Two tiered lists hard-coded name of "item": <cat_list><item> </item></cat_list>
        In Three tiered lists hard-coded name of "slot": <tier1><slot><tier2> </tier2></slot></tier1>
    """

    def _tuple(self, keyw, lst):
        text = []
        for item in lst:
            text.append(self.run(keyw, item))
        return "".join(text)

    def _dict(self, keyw, lst):
        text = []
        for key in lst.keys():
            text.append(self.run(key, lst[key]))
        if keyw:
            return "<%s>%s</%s>\n" % (keyw, "".join(text), keyw)
        else:
            return ""

    def _list(self, keyw, lst):
        text = []
        for cat in lst:
            if isinstance(cat, dict):
                text.append(self._dict(plural_to_single(keyw, "slot"), cat))
            elif isinstance(cat, list):
                text.append(self._list(plural_to_single(keyw, "list"), cat))
            elif isinstance(cat, tuple):
                text.append(self._tuple(plural_to_single(keyw, "tuple"), cat))
            else:
                if not isinstance(cat, str):
                    cat = str(cat)
                name = plural_to_single(keyw, "item")
                text.append("<%s>%s</%s>\n" % (name, xml_name(cat), name))
        if keyw:
            return "<%s>%s</%s>\n" % (keyw, "".join(text), keyw)
        else:
            return ""

    def run(self, keyw, lst):
        if isinstance(lst, dict):
            text = self._dict(keyw, lst)
        elif isinstance(lst, list):
            text = self._list(keyw, lst)
        elif isinstance(lst, tuple):
            text = self._tuple(keyw, lst)
        elif keyw:
            text = "<%s>%s</%s>\n" % (keyw, xml_name(lst), keyw)
        else:
            text = ""
        return text


def _config_item_name(kwargs: QueryParams) -> Optional[str]:
    """Name of the item to set in a multi-item section, from 'keyword' or 'name'"""
    return kwargs.get("keyword") or kwargs.get("name") or None


def handle_server_api(kwargs: QueryParams) -> Optional[str]:
    """Special handler for API-call 'set_config' [servers]"""
    if name := _config_item_name(kwargs):
        name = config.ConfigServer.update_or_create(name, kwargs).name
        sabnzbd.Downloader.update_server(name)
    return name


def handle_sorter_api(kwargs: QueryParams) -> Optional[str]:
    """Special handler for API-call 'set_config' [sorters]"""
    if name := _config_item_name(kwargs):
        name = config.ConfigSorter.update_or_create(name, kwargs).name
    return name


def handle_indexer_api(kwargs: QueryParams) -> Optional[str]:
    """Special handler for API-call 'set_config' [indexers]"""
    if name := _config_item_name(kwargs):
        name = config.ConfigIndexer.update_or_create(name, kwargs).name
        sabnzbd.nzbsearch.invalidate_categories()
    return name


def handle_rss_api(kwargs: QueryParams) -> Optional[str]:
    """Special handler for API-call 'set_config' [rss]"""
    if not (name := _config_item_name(kwargs)):
        return None

    name = config.ConfigRSS.update_or_create(name, kwargs).name

    action = kwargs.get("filter_action")
    if action in ("add", "update"):
        filter_kwargs = dict(kwargs)
        filter_kwargs["feed"] = name
        sabnzbd.interface.do_upd_rss_filter(filter_kwargs)

    elif action == "delete":
        filter_kwargs = dict(kwargs)
        filter_kwargs["feed"] = name
        sabnzbd.interface.do_del_rss_filter(filter_kwargs)

    return name


def handle_cat_api(kwargs: QueryParams) -> Optional[str]:
    """Special handler for API-call 'set_config' [categories]"""
    if name := _config_item_name(kwargs):
        name = name.lower()
        name = config.ConfigCat.update_or_create(name, kwargs).name
    return name


def test_nntp_server_dict(kwargs: QueryParams) -> tuple[bool, str]:
    """Will connect (blocking) to the NNTP server and report back any errors"""
    host = kwargs.get("host", "").strip()
    port = int_conv(kwargs.get("port", 0))
    username = kwargs.get("username", "").strip()
    password = kwargs.get("password", "").strip()
    server = kwargs.get("server", "").strip()
    connections = int_conv(kwargs.get("connections", 1))
    timeout = int_conv(kwargs.get("timeout", DEF_NETWORKING_TEST_TIMEOUT))
    ssl = int_conv(kwargs.get("ssl", 0))
    ssl_verify = int_conv(kwargs.get("ssl_verify", 3))
    ssl_ciphers = kwargs.get("ssl_ciphers", "").strip()
    pipelining_requests = int_conv(kwargs.get("pipelining_requests", DEF_PIPELINING_REQUESTS))

    if not host:
        return False, T("The hostname is not set.")

    if not connections:
        return False, T("There are no connections set. Please set at least one connection.")

    if not port:
        if ssl:
            port = 563
        else:
            port = 119

    if not timeout:
        # Lower value during new server testing
        timeout = DEF_NETWORKING_TEST_TIMEOUT

    if "*" in password and not password.strip("*"):
        # If the password is masked, try retrieving it from the config
        if srv := config.get_servers().get(server):
            password = srv.password()
        else:
            return False, T("Password masked in ******, please re-enter")

    try:
        test_server = sabnzbd.downloader.Server(
            server_id=-1,
            displayname="",
            host=host,
            port=port,
            timeout=timeout,
            threads=0,
            priority=0,
            use_ssl=ssl,
            ssl_verify=ssl_verify,
            ssl_ciphers=ssl_ciphers,
            pipelining_requests=pipelining_requests,
            username=username,
            password=password,
        )
    except Exception:
        return False, T("Invalid server details")

    # All exceptions are caught internally
    test_server.request_addrinfo_blocking()
    if not test_server.addrinfo:
        # so NNTP connection was tried, but did not succeed: no addrinfo. Possible causes:
        # - user has filled out an indexer as newsserver. Not good.
        # - user has filled out a weird port on which there is no newsserver
        # - generic network problem (?)
        test_server.timeout = DEF_NETWORKING_TEST_TIMEOUT  # force a short timeout

        # let's try well-known ports: HTTP and NTTP(S)
        port_working = {80: False, 119: False, 563: False}
        for port_to_check in port_working:
            # Don't re-check if it was already tried by user
            if port_to_check != port:
                test_server.port = port_to_check
                test_server.request_addrinfo_blocking()
                port_working[port_to_check] = bool(test_server.addrinfo)

        if not port_working[119] and not port_working[563] and port_working[80]:
            # That's a webserver, not a newsserver!
            return False, T(
                "Could not connect to %s on port %s. It appears that %s operates as a web server (port 80), "
                "possibly an indexer, not a usenet server. You have to fill a usenet server."
            ) % (host, port, host)
        elif port not in (119, 563):
            # User specified a weird port, so check if regular ones do work
            if port_working[563]:
                return False, T(
                    "Could not connect to %s on port %s. Use the default usenet settings: port 563 and SSL turned on"
                ) % (host, port)
            if port_working[119]:
                return False, T(
                    "Could not connect to %s on port %s. Use the default usenet settings: port 119 and SSL turned off"
                ) % (host, port)

        # Sorry, no clever analysis:
        return False, T('Server address "%s:%s" is not valid.') % (host, port)

    nw = NewsWrapper(server=test_server, thrdnum=-1, block=True)
    nntp_code: int = 0
    nntp_message: str = ""

    def on_response(code: int, message: str):
        nonlocal nntp_code, nntp_message
        nntp_code = code
        nntp_message = message

    try:
        nw.init_connect()
        while test_server.active and nw.nntp:
            nw.write()
            nw.read(on_response=on_response)
            if nw.ready:
                break

    except TimeoutError:
        if port != 119 and not ssl:
            return False, T("Timed out: Try enabling SSL or connecting on a different port.")
        else:
            return False, T("Timed out")

    except socket.error as err:
        # Trying SSL on non-SSL port?
        if match_str(str(err), ("unknown protocol", "wrong version number")):
            return False, T("Unknown SSL protocol: Try disabling SSL or connecting on a different port.")
        logging.info("Traceback: ", exc_info=True)
        return False, T("Could not determine connection result (%s)") % str(err)

    except NNTPPermanentError:
        # Handled by the code below
        pass

    except Exception as err:
        logging.info("Traceback: ", exc_info=True)
        return False, T("Could not determine connection result (%s)") % str(err)

    if not username or not password:
        nw.queue_command(b"ARTICLE <test@home>\r\n")
        try:
            nw.write()
            nw.read(on_response=on_response)
        except Exception as err:
            # Some internal error, not always safe to close connection
            logging.info("Traceback: ", exc_info=True)
            return False, T("Could not determine connection result (%s)") % str(err)

    # Parse result
    return_status = ()
    if nntp_code:
        if nntp_code == 480:
            return_status = (False, T("Server requires username and password."))
        elif nntp_code < 300 or nntp_code in (411, 423, 430):
            # If no username/password set and we requested fake-article, it will return 430 Not Found
            return_status = (True, T("Connection Successful!"))
        else:
            # Pass the server message directly on to the user
            return_status = (False, nntp_message)

    # Fallback in case no data was received or unknown status
    if not return_status:
        return_status = (False, T("Could not determine connection result (%s)") % nntp_message)

    # On high-latency connections a higher pipelining setting can significantly improve speed
    if return_status[0] and nw.nntp:
        response_time_ms = round(nw.nntp.addrinfo.connection_time * 1000)
        if response_time_ms > 50 and pipelining_requests < 5:
            helpful_warning(
                T(
                    "Server %s took %d ms to respond. On high-latency connections, increasing 'Articles per request' "
                    "to a value between 5 and 10 can improve download speed. "
                    "See: https://sabnzbd.org/wiki/advanced/nntp-pipelining"
                ),
                host,
                response_time_ms,
            )

    # Close the connection and return result
    nw.hard_reset()
    return return_status


def build_status(calculate_performance: bool = False, skip_dashboard: bool = False) -> dict[str, Any]:
    # build up header full of basic information
    info = build_header(trans_functions=False)

    info["logfile"] = clip_path(sabnzbd.LOGFILE) if sabnzbd.LOGFILE else ""
    info["weblogfile"] = clip_path(sabnzbd.WEBLOGFILE)
    info["webdir"] = clip_path(info["webdir"])
    info["loglevel"] = str(cfg.log_level())
    info["folders"] = sabnzbd.NzbQueue.scan_jobs(all_jobs=False, action=False)
    info["configfn"] = clip_path(config.get_filename())
    info["warnings"] = sabnzbd.GUIHANDLER.content()

    # Calculate performance measures, if requested
    if calculate_performance:
        # PyStone
        sabnzbd.PYSTONE_SCORE = getpystone()

        # Disk speed of download (aka incomplete) and complete directory:
        sabnzbd.DOWNLOAD_DIR_SPEED = diskspeedmeasure(sabnzbd.cfg.download_dir.get_path())
        sabnzbd.COMPLETE_DIR_SPEED = diskspeedmeasure(sabnzbd.cfg.complete_dir.get_path())

        # Internet bandwidth
        sabnzbd.INTERNET_BANDWIDTH = internetspeed()

    # How often did we delay?
    info["delayed_assembler"] = sabnzbd.BPSMeter.delayed_assembler

    # Dashboard: Speed and load of System
    info["loadavg"] = loadavg()
    info["pystone"] = sabnzbd.PYSTONE_SCORE

    # Dashboard: Speed of Download directory:
    info["downloaddir"] = cfg.download_dir.get_clipped_path()
    info["downloaddirspeed"] = sabnzbd.DOWNLOAD_DIR_SPEED

    # Dashboard: Speed of Complete directory:
    info["completedir"] = cfg.complete_dir.get_clipped_path()
    info["completedirspeed"] = sabnzbd.COMPLETE_DIR_SPEED

    # Dashboard: Measured download-speed
    info["internetbandwidth"] = sabnzbd.INTERNET_BANDWIDTH

    # Dashboard: Connection information
    if not skip_dashboard:
        info["active_socks5_proxy"] = active_socks5_proxy()
        info["localipv4"] = local_ipv4()
        info["publicipv4"] = public_ipv4()
        info["ipv6"] = public_ipv6()
        info["dnslookup"] = dnslookup()

    info["servers"] = []
    # Servers-list could be modified during iteration, so we need a copy
    for server in sabnzbd.Downloader.servers[:]:
        activeconn = sum(nw.ready for nw in server.idle_threads.copy())
        serverconnections = []
        for nw in server.busy_threads.copy():
            if nw.ready:
                activeconn += 1
            if article := nw.article:
                serverconnections.append(
                    {
                        "thrdnum": nw.thrdnum,
                        "art_name": article.article,
                        "nzf_name": article.nzf.filename,
                        "nzo_name": article.nzf.nzo.final_name,
                    }
                )

        server_info = {
            "servername": server.displayname,
            "serveractive": server.active,
            "serveractiveconn": activeconn,
            "servertotalconn": server.threads,
            "serverconnections": serverconnections,
            "serverssl": server.ssl,
            "serversslinfo": server.ssl_info,
            "serveripaddress": None,
            "servercanonname": None,
            "serverwarning": server.warning,
            "servererror": server.errormsg,
            "serverpriority": server.priority,
            "serveroptional": server.optional,
            "serverbps": to_units(sabnzbd.BPSMeter.server_bps.get(server.id, 0)),
        }

        # Only add this information if we are connected
        if activeconn and server.addrinfo:
            server_info["serveripaddress"] = server.addrinfo.ipaddress
            server_info["servercanonname"] = server.addrinfo.canonname

        if server.request and not server.addrinfo:
            server_info["serverwarning"] = T("Resolving address")

        info["servers"].append(server_info)

    return info


def build_queue(
    start: int = 0,
    limit: int = 0,
    search: Optional[str] = None,
    categories: Optional[list[str]] = None,
    priorities: Optional[list[str]] = None,
    statuses: Optional[list[str]] = None,
    nzo_ids: Optional[list[str]] = None,
) -> dict[str, Any]:
    info = build_header(for_template=False)
    (
        queue_bytes_total,
        queue_bytes_left,
        bytes_left_previous_page,
        nzo_list,
        queue_fullsize,
        nzos_matched,
    ) = sabnzbd.NzbQueue.queue_info(
        search=search,
        categories=categories,
        priorities=priorities,
        statuses=statuses,
        nzo_ids=nzo_ids,
        start=start,
        limit=limit,
    )

    info["kbpersec"] = "%.2f" % (sabnzbd.BPSMeter.bps / KIBI)
    info["speed"] = to_units(sabnzbd.BPSMeter.bps)
    info["mbleft"] = "%.2f" % (queue_bytes_left / MEBI)
    info["mb"] = "%.2f" % (queue_bytes_total / MEBI)
    info["sizeleft"] = to_units(queue_bytes_left, "B")
    info["size"] = to_units(queue_bytes_total, "B")
    info["noofslots_total"] = queue_fullsize
    info["noofslots"] = nzos_matched
    info["start"] = start
    info["limit"] = limit
    info["finish"] = start + limit

    if sabnzbd.Downloader.paused or sabnzbd.Downloader.paused_for_postproc:
        status = Status.PAUSED
    elif sabnzbd.BPSMeter.bps > 0:
        status = Status.DOWNLOADING
    else:
        status = Status.IDLE
    info["status"] = status
    info["timeleft"] = calc_timeleft(queue_bytes_left, sabnzbd.BPSMeter.bps)

    n = start
    running_bytes = bytes_left_previous_page
    slotinfo = []
    for nzo in nzo_list:
        mbleft = nzo.remaining / MEBI
        mb = nzo.bytes / MEBI

        slot = {}
        slot["index"] = n
        slot["nzo_id"] = str(nzo.nzo_id)
        slot["unpackopts"] = str(opts_to_pp(nzo.repair, nzo.unpack, nzo.delete))
        slot["priority"] = INTERFACE_PRIORITIES.get(nzo.priority, NORMAL_PRIORITY)
        slot["script"] = nzo.script if nzo.script else "None"
        slot["filename"] = nzo.final_name
        slot["labels"] = nzo.labels
        slot["password"] = nzo.password if nzo.password else ""
        slot["cat"] = nzo.cat if nzo.cat else "None"
        slot["mbleft"] = "%.2f" % mbleft
        slot["mb"] = "%.2f" % mb
        slot["size"] = to_units(nzo.bytes, "B")
        slot["sizeleft"] = to_units(nzo.remaining, "B")
        slot["percentage"] = "%s" % (int(((mb - mbleft) / mb) * 100)) if mb != mbleft else "0"
        slot["mbmissing"] = "%.2f" % (nzo.bytes_missing / MEBI)
        slot["direct_unpack"] = nzo.direct_unpack_progress

        if not sabnzbd.Downloader.paused and nzo.status not in (Status.PAUSED, Status.FETCHING, Status.GRABBING):
            if nzo.propagation_delay_left:
                slot["status"] = Status.PROPAGATING
            elif nzo.status == Status.CHECKING:
                slot["status"] = Status.CHECKING
            else:
                slot["status"] = Status.DOWNLOADING
        else:
            # Ensure compatibility of API status
            if nzo.status == Status.DELETED or nzo.priority == FORCE_PRIORITY:
                nzo.status = Status.DOWNLOADING
            slot["status"] = nzo.status

        if (
            sabnzbd.Downloader.paused
            or sabnzbd.Downloader.paused_for_postproc
            or nzo.propagation_delay_left
            or nzo.status not in (Status.DOWNLOADING, Status.FETCHING, Status.QUEUED)
        ) and nzo.priority != FORCE_PRIORITY:
            slot["timeleft"] = "0:00:00"
        else:
            running_bytes += nzo.remaining
            slot["timeleft"] = calc_timeleft(running_bytes, sabnzbd.BPSMeter.bps)

        # Do not show age when it's not known
        if nzo.avg_date.year < 2000:
            slot["avg_age"] = "-"
        else:
            slot["avg_age"] = calc_age(nzo.avg_date)

        # Add timestamp when the item was added to the queue
        slot["time_added"] = nzo.time_added

        slotinfo.append(slot)
        n += 1

    if slotinfo:
        info["slots"] = slotinfo
    else:
        info["slots"] = []

    return info


def fast_queue() -> tuple[bool, int, float, str]:
    """Return paused, bytes_left, bpsnow, time_left"""
    bytes_left = sabnzbd.sabnzbd.NzbQueue.remaining()
    paused = sabnzbd.Downloader.paused
    bpsnow = sabnzbd.BPSMeter.bps
    time_left = calc_timeleft(bytes_left, bpsnow)
    return paused, bytes_left, bpsnow, time_left


def build_file_list(nzo_id: str) -> list[dict[str, Any]]:
    """Build file lists for specified job"""
    jobs = []
    nzo = sabnzbd.sabnzbd.NzbQueue.get_nzo(nzo_id)
    if nzo:
        for nzf in nzo.finished_files:
            jobs.append(
                {
                    "filename": nzf.filename,
                    "mbleft": "%.2f" % (nzf.bytes_left / MEBI),
                    "mb": "%.2f" % (nzf.bytes / MEBI),
                    "bytes": "%.2f" % nzf.bytes,
                    "age": calc_age(nzf.date),
                    "nzf_id": nzf.nzf_id,
                    "status": "finished",
                }
            )

        for nzf in nzo.files:
            jobs.append(
                {
                    "filename": nzf.filename,
                    "mbleft": "%.2f" % (nzf.bytes_left / MEBI),
                    "mb": "%.2f" % (nzf.bytes / MEBI),
                    "bytes": "%.2f" % nzf.bytes,
                    "age": calc_age(nzf.date),
                    "nzf_id": nzf.nzf_id,
                    "status": "active",
                }
            )

        # extrapars can change during iteration
        for parset in nzo.extrapars.keys():
            extrapar_set = nzo.extrapars.get(parset, [])
            for nzf in extrapar_set[:]:
                # Prevent listing files twice
                if nzf not in nzo.files and nzf not in nzo.finished_files:
                    jobs.append(
                        {
                            "filename": nzf.filename,
                            "set": nzf.setname,
                            "mbleft": "%.2f" % (nzf.bytes_left / MEBI),
                            "mb": "%.2f" % (nzf.bytes / MEBI),
                            "bytes": "%.2f" % nzf.bytes,
                            "age": calc_age(nzf.date),
                            "nzf_id": nzf.nzf_id,
                            "status": "queued",
                        }
                    )

    return jobs


def retry_job(
    job: str,
    new_nzb: Optional[UploadFile] = None,
    password: Optional[str] = None,
) -> Optional[str]:
    """Re enter failed job in the download queue"""
    if job:
        nzo_id: Optional[str] = None
        with sabnzbd.db_pool.connection() as history_db:
            futuretype, url, pp, script, cat = history_db.get_other(job)
            if futuretype:
                res, nzo_ids = sabnzbd.urlgrabber.add_url(url, pp, script, cat, dup_check=False)
                if res is AddNzbFileResult.OK:
                    nzo_id = nzo_ids[0]
            else:
                path = history_db.get_incomplete_path(job)
                nzo_id = sabnzbd.NzbQueue.repair_job(path, new_nzb, password)
            if nzo_id:
                # Only remove from history if we repaired something
                history_db.remove(job)
                return nzo_id
    return None


def del_job_files(job_paths: list[str]):
    """Remove files of each path in the list"""
    for path in job_paths:
        if path and clip_path(path).lower().startswith(cfg.download_dir.get_clipped_path().lower()):
            remove_all(path, recursive=True)


def Tspec(txt: str) -> str:
    """Translate special terms"""
    if is_none(txt):
        return T("None")
    elif txt in ("Default", "*"):
        return T("Default")
    else:
        return txt


_SKIN_CACHE = {}  # Stores pre-translated acronyms


def Ttemplate(txt: str) -> str:
    """Translation function for skin template texts, passed as $T in Cheetah templates."""
    global _SKIN_CACHE
    if txt in _SKIN_CACHE:
        return _SKIN_CACHE[txt]

    # Translate text, strip newlines to prevent breaking HTML/JS rendering, and escape quotes for safety
    # Cache provides 20x speedup on repeated accesses
    translated = T(SKIN_TEXT.get(txt, txt))
    result = translated.replace("\n", "").replace("\r", "").replace('"', "&quot;").replace("'", "&apos;")
    _SKIN_CACHE[txt] = result
    return result


def clear_trans_cache():
    """Clean cache for skin translations"""
    global _SKIN_CACHE
    _SKIN_CACHE = {}
    sabnzbd.WEBUI_READY = True


def base_redirect_response(root: str = "", **kwargs) -> RedirectResponse:
    """Create a Starlette RedirectResponse with SABnzbd URL base and query parameters"""
    url = url_for(root, **kwargs)
    if cfg.api_logging():
        logging.debug("Redirecting to %s", url)
    return RedirectResponse(url=url, status_code=302)


def url_for(path: str = "", **kwargs) -> str:
    """Build an absolute URL below the configured URL base.

    Templates reach this as $url(...), so a link never depends on the depth of the
    page it appears on: $url("config/general") yields the full scheme://host/<base>/config/general.
    Query parameters are passed as keyword arguments and a #fragment may be part of
    the path: $url("config/general#cache_limit").

    Pass absolute=False to get a root-relative URL instead (/<base>/config/general), which
    is what a Location header wants and what stays correct if the page is reached by some
    other host or scheme than the one that generated it."""
    # Split off the fragment first so query parameters stay in front of it
    path, _, fragment = path.partition("#")

    # url_base() is either empty or starts with a slash and has no trailing one,
    # so normalising the path to a single leading slash is enough to join them
    url = cfg.url_base() + "/" + path.lstrip("/")

    if kwargs:
        url = "%s?%s" % (url, urllib.parse.urlencode(kwargs))
    if fragment:
        url = "%s#%s" % (url, fragment)
    return url


def url_netloc(host: Optional[str], scheme: str, port: Optional[int]) -> str:
    """Join a host and port, leaving the port off when it is the default for the scheme.

    An explicit :80 on http or :443 on https is redundant, and carrying it around makes
    otherwise identical URLs compare as different."""
    if host is None:
        host = ""

    # Bare IPv6 addresses need bracketing before a port can be appended
    if ":" in host and not host.startswith("["):
        host = "[%s]" % host

    if port is None or (scheme == "https" and port == 443) or (scheme == "http" and port == 80):
        return host
    return "%s:%s" % (host, port)


def build_header(
    webdir: str = "",
    for_template: bool = True,
    trans_functions: bool = True,
    request: Optional[Request] = None,
) -> dict[str, Any]:
    """Build the basic header"""
    header = {}

    # We don't output everything for API
    if for_template:
        # These are functions, and cause problems for JSON
        if trans_functions:
            header["T"] = Ttemplate
            header["Tspec"] = Tspec
            header["url"] = url_for

        header["uptime"] = calc_age(sabnzbd.START)
        header["color_scheme"] = cfg.web_color()
        header["confighelpuri"] = f"https://sabnzbd.org/wiki/configuration/{sabnzbd.__version__[:3]}/"

        if request:
            header["csrf_token"] = getattr(request.state, "csrf_token", "")

        header["pid"] = os.getpid()
        header["active_lang"] = cfg.language()
        header["rtl"] = is_rtl(header["active_lang"])

        header["my_lcldata"] = clip_path(sabnzbd.DIR_LCLDATA)
        header["my_home"] = clip_path(sabnzbd.DIR_HOME)
        header["webdir"] = webdir or sabnzbd.WEB_DIR
        header["url_base"] = cfg.url_base()

        header["windows"] = sabnzbd.WINDOWS
        header["macos"] = sabnzbd.MACOS

        header["power_options"] = sabnzbd.WINDOWS or sabnzbd.MACOS or sabnzbd.LINUX_POWER
        header["pp_pause_event"] = sabnzbd.Scheduler.pp_pause_event

        header["new_release"], header["new_rel_url"] = sabnzbd.NEW_VERSION

        # Add the commit hash so static files are refreshed on nightly/development builds
        header["cache_buster"] = f"{sabnzbd.__version__}-{sabnzbd.__baseline__}"

    header["version"] = sabnzbd.__version__
    header["paused"] = bool(sabnzbd.Downloader.paused or sabnzbd.Downloader.paused_for_postproc)
    header["pause_int"] = sabnzbd.Scheduler.pause_int()
    header["paused_all"] = sabnzbd.PAUSED_ALL

    download_dir, complete_dir = diskspace_all()
    header["diskspace1"] = "%.2f" % download_dir.free
    header["diskspace2"] = "%.2f" % complete_dir.free
    header["diskspace1_norm"] = to_units(download_dir.free * GIGI)
    header["diskspace2_norm"] = to_units(complete_dir.free * GIGI)
    header["diskspacetotal1"] = "%.2f" % download_dir.size
    header["diskspacetotal2"] = "%.2f" % complete_dir.size
    header["speedlimit"] = str(sabnzbd.Downloader.bandwidth_perc)
    header["speedlimit_abs"] = str(sabnzbd.Downloader.bandwidth_limit)

    header["have_warnings"] = str(sabnzbd.GUIHANDLER.count())
    header["finishaction"] = sabnzbd.QUEUECOMPLETE

    header["quota"] = to_units(sabnzbd.BPSMeter.quota, "B")
    header["have_quota"] = bool(sabnzbd.BPSMeter.quota > 0.0)
    header["left_quota"] = to_units(sabnzbd.BPSMeter.left, "B")

    anfo = sabnzbd.ArticleCache.cache_info()
    header["cache_art"] = str(anfo.article_sum)
    header["cache_size"] = to_units(anfo.cache_size, "B")

    return header


def build_history(
    start: int,
    limit: int,
    archive: bool = False,
    search: Optional[str] = None,
    categories: Optional[list[str]] = None,
    statuses: Optional[list[str]] = None,
    nzo_ids: Optional[list[str]] = None,
) -> tuple[list[dict[str, Any]], int, int]:
    """Combine the jobs still in post-processing and the database history"""
    if not archive:
        # Grab any items that are active or queued in postproc
        postproc_queue = sabnzbd.PostProcessor.get_queue(
            search=search,
            categories=categories,
            statuses=statuses,
            nzo_ids=nzo_ids,
        )

        # Multi-page support for postproc items
        postproc_queue_size = len(postproc_queue)
        if start > postproc_queue_size:
            # On a page where we shouldn't show postproc items
            postproc_queue = []
            database_history_limit = limit
        else:
            if limit:
                postproc_queue = postproc_queue[start : start + limit]
            else:
                postproc_queue = postproc_queue[start:]
            # Remove the amount of postproc items from the db request for history items
            database_history_limit = max(limit - len(postproc_queue), 0)
        database_history_start = max(start - postproc_queue_size, 0)
    else:
        database_history_start = start
        database_history_limit = limit
        postproc_queue = []
        postproc_queue_size = 0

    # Fetch history items
    with sabnzbd.db_pool.connection() as history_db:
        if not database_history_limit:
            items, total_items = history_db.fetch_history(
                start=database_history_start,
                limit=1,
                archive=archive,
                search=search,
                categories=categories,
                statuses=statuses,
                nzo_ids=nzo_ids,
            )
            items = []
        else:
            items, total_items = history_db.fetch_history(
                start=database_history_start,
                limit=database_history_limit,
                archive=archive,
                search=search,
                categories=categories,
                statuses=statuses,
                nzo_ids=nzo_ids,
            )

    # Add the postproc items to the top of the history
    # Reverse the queue to add items to the top (faster than insert)
    items.reverse()
    add_active_history(postproc_queue, items)
    total_items += postproc_queue_size
    items.reverse()

    return items, postproc_queue_size, total_items


def add_active_history(postproc_queue: list[NzbObject], items: list[dict[str, Any]]):
    """Get the active history queue and add it to the existing items list"""
    nzo_ids = {nzo["nzo_id"] for nzo in items}

    for nzo in postproc_queue:
        # Skip already in history
        if nzo.nzo_id in nzo_ids:
            continue

        # This output has to be the same as fetch_history!
        item = {
            "completed": int(time.time()),
            "name": nzo.final_name,
            "nzb_name": nzo.filename,
            "category": nzo.cat,
            "pp": PP_LOOKUP.get(opts_to_pp(nzo.repair, nzo.unpack, nzo.delete), "X"),
            "script": nzo.script,
            "report": "",
            "url": nzo.url,
            "status": nzo.status,
            "nzo_id": nzo.nzo_id,
            "storage": "",
            "path": clip_path(nzo.download_path),
            "script_line": "",
            "download_time": nzo.nzo_info.get("download_time", 0),
            "postproc_time": 0,
            "stage_log": [],
            "downloaded": nzo.bytes_downloaded,
            "fail_message": nzo.fail_msg,
            "url_info": nzo_info_url_info(nzo.nzo_info),
            "bytes": nzo.bytes_downloaded,
            "size": to_units(nzo.bytes_downloaded, "B"),
            "duplicate_key": nzo.duplicate_key,
            "md5sum": "",
            "password": nzo.correct_password,
            "action_line": nzo.action_line,
            "loaded": nzo.pp_active,
            "retry": False,
            "archive": False,
            "time_added": nzo.time_added,
        }
        # Add stage information, in the correct order
        for stage in STAGES:
            if stage in nzo.unpack_info:
                item["stage_log"].append({"name": stage, "actions": nzo.unpack_info[stage]})

        items.append(item)


def calc_timeleft(bytesleft: float, bps: float) -> str:
    """Based on bytesleft and bps calculate the time left in the format HH:MM:SS"""
    if bytesleft <= 0 or bps <= 0:
        return "0:00:00"
    return format_time_left(int(bytesleft / bps))


def list_cats(default: bool = True) -> list[str]:
    """Return list of (ordered) categories,
    when default==False use '*' for Default category
    """
    lst = [cat["name"] for cat in config.get_ordered_categories()]
    if default:
        lst.remove("*")
        lst.insert(0, "Default")
    return lst


_PLURAL_TO_SINGLE = {
    "categories": "category",
    "servers": "server",
    "rss": "feed",
    "indexers": "indexer",
    "scripts": "script",
    "warnings": "warning",
    "files": "file",
    "jobs": "job",
}


def plural_to_single(kw, def_kw=""):
    try:
        return _PLURAL_TO_SINGLE[kw]
    except KeyError:
        return def_kw


def del_from_section(kwargs: QueryParams) -> bool:
    """Remove keyword in section"""
    section = kwargs.get("section", "")
    if section in config.SABnzbdConfig.SPECIAL_SECTIONS:
        keyword = kwargs.get("keyword")
        if keyword:
            item = config.get_config(section, keyword)
            if item:
                item.delete()
                del item
                config.save_config()
                if section == "servers":
                    sabnzbd.Downloader.update_server(keyword)
                elif section == "indexers":
                    sabnzbd.nzbsearch.invalidate_categories()
        return True
    else:
        return False


def history_remove_failed():
    """Remove all failed jobs from history, including files"""
    logging.info("Scheduled removal of all failed jobs")
    with sabnzbd.db_pool.connection() as history_db:
        del_job_files(history_db.get_failed_paths())
        history_db.remove_with_status(Status.FAILED)


def history_remove_completed():
    """Remove all completed jobs from history"""
    logging.info("Scheduled removal of all completed jobs")
    with sabnzbd.db_pool.connection() as history_db:
        history_db.remove_with_status(Status.COMPLETED)
