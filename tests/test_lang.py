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
tests.test_lang - Test stuff in sabnzbd/lang.py
"""

import os

from sabnzbd import lang
from sabnzbd.lang import is_rtl
from tests.testhelper import SAB_BASE_DIR

ROOT_DIR = os.path.dirname(SAB_BASE_DIR)


def test_is_rtl():
    # Test if a language is right-to-left
    assert not is_rtl("en")
    assert is_rtl("he")

    # edge cases
    assert not is_rtl("blabla")
    assert not is_rtl(None)


def test_list_languages(monkeypatch, tmp_path):
    monkeypatch.setattr(lang, "_DOMAIN", "SABnzbd")
    monkeypatch.setattr(lang, "_LOCALEDIR", str(tmp_path))
    assert lang.list_languages() == [("en", "English")]

    # Only languages with a compiled translation are listed
    for code in ("pt_BR", "cs", "nl"):
        (tmp_path / code / "LC_MESSAGES").mkdir(parents=True)
    for code in ("pt_BR", "cs"):
        (tmp_path / code / "LC_MESSAGES" / "SABnzbd.mo").touch()
    assert lang.list_languages() == [("cs", "Čeština"), ("en", "English"), ("pt_BR", "Português Brasileiro")]


def test_translations_are_available():
    """Every translation needs a name and, except for English, the dates of moment.js"""
    translations = {name.removesuffix(".po") for name in os.listdir(f"{ROOT_DIR}/po/main") if name.endswith(".po")}
    assert translations == set(lang.LANGUAGES)

    moment_dir = f"{ROOT_DIR}/interfaces/Glitter/templates/static/javascripts/momentjs_locale"
    moment_locales = {name.removesuffix(".js") for name in os.listdir(moment_dir)}
    assert {code.replace("_", "-").lower() for code in translations - {"en"}} == moment_locales
