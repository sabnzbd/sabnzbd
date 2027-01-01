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
sabnzbd.lang - Language support
"""

# This module should be the first non-standard import to
# be done at the top of the application's main file.
# This will ensure that the default language is available
# and the special functions are active.
# This module cannot import any application modules!!
#
# Required keywords for pygettext.py: -k T -k TT -k TN:1,2
#
# The following pseudo-builtins are provided.
# T()   Unicode translation
# TN()  Unicode translation with plural forms: TN(singular, plural, number)
# TT()  Dummy translation, use to mark table entries for POT scanning

import gettext
import builtins

__all__ = ["set_locale_info", "set_language", "list_languages", "is_rtl"]

_DOMAIN = ""  # Holds translation domain
_LOCALEDIR = ""  # Holds path to the translation base folder

# Native names of the available languages
LANGUAGES = {
    "cs": "Čeština",
    "da": "Dansk",
    "de": "Deutsch",
    "en": "English",
    "es": "Español, castellano",
    "fi": "Suomi",
    "fr": "Français",
    "he": "עִבְרִית‎",
    "it": "Italiano",
    "nb": "Norsk bokmål",
    "nl": "Nederlands",
    "pl": "Polski",
    "pt_BR": "Português Brasileiro",
    "ro": "Română",
    "ru": "русский язык",
    "sr": "српски",
    "sv": "Svenska",
    "tr": "Türkçe",
    "zh_CN": "简体中文",
}
RTL_LANGUAGES = ("he",)


def set_locale_info(domain, localedir):
    """Setup the domain and localedir for translations"""
    global _DOMAIN, _LOCALEDIR
    _DOMAIN = domain
    _LOCALEDIR = localedir


def set_language(language=None):
    """Activate language, empty language will set default texts."""
    lng = gettext.translation(_DOMAIN, _LOCALEDIR, [language or ""], fallback=True)
    builtins.__dict__["T"] = lng.gettext
    builtins.__dict__["TN"] = lng.ngettext  # Plural forms: TN(singular, plural, number)
    builtins.__dict__["TT"] = lambda x: x  # Use in text tables


def list_languages():
    """Return sorted list of (lang-code, lang-string) pairs of the available languages"""
    languages = []
    for code, name in LANGUAGES.items():
        # English is always available, the others need a compiled translation
        if code == "en" or gettext.find(_DOMAIN, _LOCALEDIR, [code]):
            languages.append((code, name))
    return languages


def is_rtl(lang):
    """returns True if given lang is a right-to-left language. Default: False."""
    return lang in RTL_LANGUAGES


# Setup a safe null-translation
set_language()
