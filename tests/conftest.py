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
tests.conftest - Setup pytest fixtures
These have to be separate otherwise SABnzbd is started multiple times!
"""

import copy
import os
import random
import shutil
import socket
import subprocess
import sys
import time
from collections import Counter
from random import randint
from warnings import warn

import pytest
import requests
from pyfakefs.fake_filesystem import OSType
from pyfakefs.fake_filesystem_unittest import Patcher

import sabnzbd
import sabnzbd.cfg as cfg
import sabnzbd.sessionstore as sessionstore
from sabnzbd.config import Option
from sabnzbd.constants import DB_HISTORY_NAME, DEF_ADMIN_DIR, DEF_INI_FILE, NORMAL_PRIORITY
from sabnzbd.filesystem import load_data, save_data
from sabnzbd.misc import port_is_free
from tests.testhelper import (
    FakeHistoryDB,
    SAB_BASE_DIR,
    SAB_CACHE_DIR,
    SAB_DATA_DIR,
    SAB_HOST,
    SAB_NEWSSERVER_HOST,
    SAB_NEWSSERVER_PORT,
    SAB_PORT,
    get_api_result,
    get_url_result,
    wait_for,
)

# Random values are the same in every run with the same seed. The pytest-xdist workers inherit it.
TEST_SEED = os.environ.setdefault("TEST_SEED", str(random.randrange(10**6)))


def pytest_report_header():
    return f"random values: repeat this run with the environment variable TEST_SEED={TEST_SEED}"


def pytest_collectstart(collector):
    """Random parameters do not depend on which other files are collected"""
    random.seed(TEST_SEED + collector.nodeid)


@pytest.fixture(scope="class", autouse=True)
def seed_random_class(request):
    """For the fixtures that are shared by a class"""
    random.seed(TEST_SEED + request.node.nodeid)


@pytest.fixture(autouse=True)
def seed_random(request):
    """Random values do not depend on which other tests ran before"""
    random.seed(TEST_SEED + request.node.nodeid)


def pytest_sessionstart(session):
    """Compile missing language files before the pytest-xdist workers start, as make_mo can't run in parallel"""
    root_dir = os.path.dirname(SAB_BASE_DIR)
    if not hasattr(session.config, "workerinput") and not os.path.isdir(os.path.join(root_dir, "locale")):
        subprocess.run([sys.executable, "tools/make_mo.py"], cwd=root_dir, check=True, timeout=30)


def pytest_collection_modifyitems(items):
    """Start with the slow functional tests and then the largest files, so all workers are done at the same time.
    The workers get a file at a time, so SABnzbd is only started once for all tests in it."""
    tests_per_file = Counter(item.path for item in items)
    items.sort(key=lambda item: (not item.path.name.startswith("test_functional"), -tests_per_file[item.path]))


@pytest.fixture(autouse=True)
def config_env(monkeypatch, request):
    """Change config-values on the fly, per test"""
    monkeypatch.setattr(sabnzbd.config, "CONFIG", sabnzbd.config.SABnzbdConfig())

    # Add default categories
    sabnzbd.config.ConfigCat("*", {"order": 0, "pp": "3", "script": "None", "priority": NORMAL_PRIORITY})
    sabnzbd.config.ConfigCat("movies", {"order": 1})
    sabnzbd.config.ConfigCat("tv", {"order": 2})
    sabnzbd.config.ConfigCat("audio", {"order": 3})
    sabnzbd.config.ConfigCat("software", {"order": 4})

    for attr in dir(cfg):
        if isinstance(getattr(cfg, attr), Option):
            option = copy.copy(getattr(cfg, attr))
            monkeypatch.setattr(cfg, attr, option)
            sabnzbd.config.add_to_database(option.section, option.keyword, option)

    marker = request.node.get_closest_marker("config")
    if marker is None:
        # No config changes for this test
        yield
        return

    if marker.args:
        config = marker.args[0]

        if callable(config):
            if not hasattr(request.node, "callspec"):
                raise RuntimeError("Dynamic config requires parameterized test")
            config = config(request.node.callspec.params)
    else:
        if not hasattr(request.node, "callspec"):
            raise RuntimeError("@pytest.mark.config requires parameterized 'config'")
        config = request.node.callspec.params.get("config")
        if config is None:
            raise RuntimeError("Missing 'config' param for @pytest.mark.config")

    # Setting up as requested
    for item, val in config.items():
        getattr(cfg, item).set(val)

    yield


@pytest.fixture(autouse=True)
def platform_env(monkeypatch, request):
    """Change platform-values on the fly, per test"""
    marker = request.node.get_closest_marker("platform")
    if marker is None:
        # No platform changes for this test
        yield
        return

    if marker.args:
        platform_name = marker.args[0]

        if callable(platform_name):
            if not hasattr(request.node, "callspec"):
                raise RuntimeError("Dynamic platform requires parameterized test")
            platform_name = platform_name(request.node.callspec.params)
    else:
        if not hasattr(request.node, "callspec"):
            raise RuntimeError("@pytest.mark.platform requires parameterized 'platform'")
        platform_name = request.node.callspec.params.get("platform")
        if platform_name is None:
            raise RuntimeError("Missing 'platform' param for @pytest.mark.platform")

    if platform_name == "win32":
        monkeypatch.setattr(sabnzbd, "WINDOWS", True)
        monkeypatch.setattr(sabnzbd, "MACOS", False)
    elif platform_name == "macos":
        monkeypatch.setattr(sabnzbd, "WINDOWS", False)
        monkeypatch.setattr(sabnzbd, "MACOS", True)
    elif platform_name == "linux":
        monkeypatch.setattr(sabnzbd, "WINDOWS", False)
        monkeypatch.setattr(sabnzbd, "MACOS", False)
    else:
        raise ValueError(f"Unknown platform: {platform_name}")

    yield platform_name


@pytest.fixture()
def fake_fs(request):
    """Create fake filesystem"""
    fake_fs_marker = request.node.get_closest_marker("fake_fs")
    platform_marker = request.node.get_closest_marker("platform")

    with Patcher() as patcher:
        if platform_marker:
            os_map = {"win32": OSType.WINDOWS, "macos": OSType.MACOS, "linux": OSType.LINUX}
            patcher.fs.os = os_map.get(platform_marker.args[0], patcher.fs.os)

        if fake_fs_marker:
            options = fake_fs_marker.args[0] if fake_fs_marker.args else {}

            for key, val in options.items():
                if key == "create_dirs":
                    # Special case: create directories
                    for dir_path in val:
                        patcher.fs.makedirs(dir_path, mode=755, exist_ok=True)
                        # Verify the fake filesystem does its thing
                        assert os.path.exists(dir_path) is True
                elif hasattr(patcher.fs, key):
                    setattr(patcher.fs, key, val)
                else:
                    raise AttributeError(f"fake_fs has no attribute '{key}'")

        yield patcher.fs


@pytest.fixture
def sleepless(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda _: None)
    yield


@pytest.fixture(scope="session")
def warm_up_guessit():
    """Force guessit to load its bundled config before any fake filesystem is active."""
    import guessit

    guessit.api.guessit("Warm.Up.S01E01.1080p.mkv")


@pytest.fixture(scope="session", autouse=True)
def skip_hostname_lookup():
    """Every HTTPServer looks up its hostname when it starts, which can take 35 seconds on macOS.
    See https://github.com/actions/runner-images/issues/14409"""
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(socket, "getfqdn", lambda name="": name or socket.gethostname())
        yield


@pytest.fixture(scope="session")
def httpserver_listen_address():
    """Avoid localhost, it tries IPv6 first and that takes 2 seconds per connection on Windows"""
    return "127.0.0.1", 0


@pytest.fixture(scope="module")
def clean_cache_dir(request):
    # Remove cache if already there. PermissionError is retried (not swallowed):
    # on Windows a just-stopped instance can hold file handles for a moment, and
    # skipping the clean-up would leave a previous module's state behind.
    for x in range(100):
        try:
            if os.path.exists(SAB_CACHE_DIR):
                shutil.rmtree(SAB_CACHE_DIR)
            # Create an empty placeholder
            os.makedirs(SAB_CACHE_DIR)
            break
        except OSError:
            time.sleep(0.1)
    else:
        pytest.fail("Failed to freshen up cache dir %s" % SAB_CACHE_DIR)

    yield request

    # Best-effort cleanup. A lingering handle on Windows (from the just-stopped
    # instance, Defender, or the indexer) shouldn't fail teardown, and every
    # worker uses its own isolated cache dir, so leftovers can't leak between
    # workers. The setup phase above re-freshens the dir anyway.
    shutil.rmtree(SAB_CACHE_DIR, ignore_errors=True)


@pytest.fixture(scope="module")
def run_sabnzbd(clean_cache_dir, request):
    """Start SABnzbd (with translations). A number of key configuration parameters are defined
    in testhelper.py (SAB_* variables). Scope is set to 'module' to prevent configuration
    changes made during functional tests from causing failures in unrelated tests."""

    def shutdown_sabnzbd():
        # Shutdown SABnzbd
        try:
            get_api_result("shutdown", SAB_HOST, SAB_PORT)
        except requests.ConnectionError:
            sabnzbd_process.kill()
        except Exception as err:
            warn("Failed to shutdown the sabnzbd process: %s" % err)

        # Wait for the process to fully exit before returning. The shutdown request
        # returns as soon as it is accepted, but the instance keeps saving state to
        # the shared cache dir and holds the fixed port for a moment afterwards. The
        # next module's clean_cache_dir/start-up would otherwise race with it.
        try:
            sabnzbd_process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            sabnzbd_process.kill()
            sabnzbd_process.communicate(timeout=30)

        # The tracked PID exiting is not proof the instance is gone: SAB_PORT is a
        # single random port reused by every module in the session, and a lingering
        # instance (slow shutdown, re-exec, orphaned worker) keeps re-saving its own
        # config over the shared cache dir. That is what intermittently wipes the
        # freshly-copied module ini (e.g. dropping the converted [sorters] section).
        # Block until the port is actually free so the next module starts clean.
        if not wait_for(lambda: port_is_free(SAB_HOST, SAB_PORT), timeout=15):
            sabnzbd_process.kill()
            warn("Port %s:%s still in use after SABnzbd shutdown" % (SAB_HOST, SAB_PORT))

    # Allow the test file to specify what ini to load; if none given, use the basic one by default
    ini_file = getattr(request.module, "INI_FILE", "sabnzbd.basic.ini")

    # Copy basic config file with API key
    shutil.copyfile(os.path.join(SAB_DATA_DIR, ini_file), os.path.join(SAB_CACHE_DIR, DEF_INI_FILE))

    # Start SABnzbd and continue
    sabnzbd_process = subprocess.Popen(
        [
            sys.executable,
            os.path.join(SAB_BASE_DIR, "..", "SABnzbd.py"),
            "--new",
            "--server",
            "%s:%s" % (SAB_HOST, str(SAB_PORT)),
            "--browser",
            "0",
            "--logging",
            "2",
            "--config",
            SAB_CACHE_DIR,
        ]
    )

    # Wait for SAB to respond. Also bail out early if the process died during
    # start-up, otherwise we'd keep polling a port that a stale instance may own.
    for _ in range(600):
        if sabnzbd_process.poll() is not None:
            pytest.fail("SABnzbd exited during start-up (code %s)" % sabnzbd_process.returncode)
        try:
            get_url_result()
            # Woohoo, we're up!
            break
        except requests.ConnectionError:
            time.sleep(0.05)
    else:
        # Make sure we clean up
        shutdown_sabnzbd()
        raise requests.ConnectionError()

    yield

    shutdown_sabnzbd()


@pytest.fixture(scope="session")
def run_sabnews(request):
    """Start SABNews, shared across the pytest session."""
    # Start SABNews on this worker's own host/port so parallel workers don't
    # collide on a single fixed newsserver port.
    sabnews_process = subprocess.Popen(
        [
            sys.executable,
            os.path.join(SAB_BASE_DIR, "sabnews.py"),
            "-s",
            SAB_NEWSSERVER_HOST,
            "-p",
            str(SAB_NEWSSERVER_PORT),
        ]
    )

    yield

    # Shutdown SABNews
    try:
        sabnews_process.kill()
        sabnews_process.communicate(timeout=10)
    except Exception as err:
        warn("Failed to shutdown the sabnews process: %s" % err)


@pytest.fixture(scope="class")
def generate_fake_history(request):
    """Add fake entries to the history db"""
    history_size = randint(42, 81)
    try:
        history_db = os.path.join(SAB_CACHE_DIR, DEF_ADMIN_DIR, DB_HISTORY_NAME)
        with FakeHistoryDB(history_db) as fake_history:
            fake_history.add_fake_history_jobs(history_size)
            # Make history parameters available to the test class
            request.cls.history_category_options = fake_history.category_options
            request.cls.history_distro_names = fake_history.distro_names
            request.cls.history_size = history_size
    except Exception:
        pytest.fail("Failed to add fake entries to history db %s" % history_db)

    return


@pytest.fixture(scope="function")
def update_history_specs(request):
    """Update the history size at the start of every test"""
    if request.function.__name__.startswith("test_"):
        json = get_api_result(
            "history",
            SAB_HOST,
            SAB_PORT,
            extra_arguments={"limit": request.cls.history_size},
        )
        request.cls.history_size = len(json["history"]["slots"])

    # Test o'clock
    return


@pytest.fixture
def session_store(tmp_path, monkeypatch):
    """Wire sabnzbd.SessionStore to a store that saves into tmp_path"""
    monkeypatch.setattr(sessionstore, "save_admin", lambda data, name: save_data(data, name, str(tmp_path)))
    monkeypatch.setattr(
        sessionstore, "load_admin", lambda name, **kwargs: load_data(name, str(tmp_path), remove=False, silent=True)
    )
    store = sessionstore.SessionStore()
    monkeypatch.setattr(sabnzbd, "SessionStore", store, raising=False)
    return store
