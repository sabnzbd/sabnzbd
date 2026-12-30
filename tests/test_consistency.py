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
tests.test_consistency - Keep things consistent
"""

import os
import re
import importlib.metadata

import lxml.html
import pytest
import requests
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

import sabnzbd
from sabnzbd.skintext import SKIN_TEXT
from tests.testhelper import SAB_HOST, SAB_PORT


class TestVersion:
    def test_sabctools_version_match(self):
        with open("requirements.txt", "r") as reqs:
            assert f"sabctools=={sabnzbd.constants.SABCTOOLS_VERSION_REQUIRED}" in reqs.read()

    def test_apprise_dependencies_listed(self):
        """The requirements are installed without dependencies, so all of them must be listed"""
        with open("requirements.txt", "r") as reqs:
            listed = {canonicalize_name(name) for name in re.findall(r"^[\w.-]+", reqs.read(), re.MULTILINE)}

        dependencies = [Requirement(dependency) for dependency in importlib.metadata.requires("apprise")]
        needed = {
            canonicalize_name(dependency.name)
            for dependency in dependencies
            if not dependency.marker or dependency.marker.evaluate({"extra": ""})
        }
        # Only used for the timezone option of Apprise URLs on Windows, but adds 600+ files to the binaries
        ignored = {"tzdata"}
        assert not needed - listed - ignored


class TestSkintext:
    def test_skintext(self):
        # Make one giant string of all the text for semi-efficient search
        combined_files = ""
        for dirname, dirnames, filenames in os.walk("interfaces"):
            for filename in filenames:
                # Only .tmpl and .htm(l) files
                if ".tmpl" in filename or ".htm" in filename:
                    with open(os.path.join(dirname, filename), "r") as myfile:
                        data = myfile.read().replace("\n", "")
                    combined_files = combined_files + data

        # Items to ignore, we might use them in the future!
        to_ignore = ("sch-", "hours", "removeNZB", "purgeNZBs", "purgeQueue", "menu-home")

        # Search for translation function
        not_found = []
        for key in SKIN_TEXT:
            if "T('" + key not in combined_files and 'T("' + key not in combined_files:
                if not key.startswith(to_ignore):
                    not_found.append(key)

        # If anything shows up, the translation string is no longer used and should be removed!
        assert not not_found


# @pytest.mark.skipif(os.environ.get("GITHUB_REF_NAME", "") != "develop", reason="Only check on develop branch")
@pytest.mark.usefixtures("run_sabnzbd")
class TestWiki:
    def test_added_wiki_entries(self):
        """Test that every option has a Wiki entry, and removed options are removed from the wiki"""
        wiki_diff = {}
        config_diff = {}
        for url in ("general", "switches", "special"):
            config_tree = lxml.html.fromstring(
                requests.get(
                    "http://%s:%s/config/%s/" % (SAB_HOST, SAB_PORT, url),
                    headers={"User-Agent": "SABnzbd/%s" % sabnzbd.__version__},
                ).content
            )
            # Have to remove some decorating stuff and empty values
            config_labels = [
                label.lower().strip().strip(" ()") for label in config_tree.xpath("//fieldset//label/text()")
            ]
            config_labels = [label for label in config_labels if label]

            # Parse the version info to get the right Wiki version
            version = re.search(r"(\d+\.\d+)\.(\d+)([a-zA-Z]*)(\d*)", sabnzbd.__version__).group(1)
            wiki_tree = lxml.html.fromstring(
                requests.get(
                    "https://sabnzbd.org/wiki/configuration/%s/%s" % (version, url),
                    headers={"User-Agent": "SABnzbd/%s" % sabnzbd.__version__},
                ).content
            )

            # Special-page needs different label locator
            label_element = "code" if "special" in url else "strong"
            wiki_labels = [label.lower() for label in wiki_tree.xpath("//tbody/tr/td[1]/%s/text()" % label_element)]

            wiki_diff[url] = set(config_labels) - set(wiki_labels)
            assert not wiki_diff[url]

            # There can be a difference, for example Windows-only options are not shown on macOS
            config_diff[url] = set(wiki_labels) - set(config_labels)
            # Add print() to see this difference
