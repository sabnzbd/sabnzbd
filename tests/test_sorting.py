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
tests.test_sorting - Testing functions in sorting.py
"""

import datetime
import os
import sys
from copy import copy
from itertools import product
from random import randint

import guessit
import pytest

import sabnzbd
from sabnzbd import sorting
from sabnzbd.constants import GUESSIT_PART_INDICATORS
from tests.testhelper import create_file


@pytest.fixture(scope="module", autouse=True)
def cached_guessit():
    """Most of the time is spent on guessing, while many tests use the same names"""
    guessit_api = guessit.api.guessit
    guesses = {}

    def cached_guess(name, options=None):
        key = (name, str(options))
        if key not in guesses:
            guesses[key] = guessit_api(name, options)
        # The guess is modified afterwards
        return copy(guesses[key])

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(guessit.api, "guessit", cached_guess)
        yield


def make_sorter(job_name, path, sort_string, category="*", label="", is_active=1, sort_types=(0,), cats=("*",)):
    return sorting.Sorter(
        None,
        job_name,
        os.fspath(path),
        category,
        False,
        {
            "name": "test_sorter",
            "order": 0,
            "min_size": 512,
            "multipart_label": label,
            "sort_string": sort_string,
            "sort_cats": cats,
            "sort_type": sort_types,
            "is_active": is_active,
        },
    )


class TestSortingFunctions:
    @pytest.mark.parametrize(
        "name, result",
        [
            (
                "2147.Confinement.2015.1080p.WEB-DL.DD5.1.H264-EMRG",
                {"type": "movie", "title": "2147 Confinement"},
            ),  # Digit at the start
            (
                "2146.Confinement.1080p.WEB-DL.DD5.1.H264-EMRG",
                {"type": "movie", "title": "2146 Confinement"},
            ),  # No year, guessit sets type to episode
            ("Setup.exe", {"type": "unknown", "title": "Setup exe"}),  # Guessit uses 'movie' as its default type
            (
                "25.817.hdtv-rofl",
                {"type": "episode", "title": "25", "season": 8, "episode": 17},
            ),  # Guessit comes up with bad episode info: [25, 17]
            (
                "The.Wonders.of.Usenet.E08.2160p-SABnzbd",
                {"type": "episode", "season": 1, "episode": 8},
            ),  # Episode without season
            (
                "Glade Runner 2094 2022.avi",
                {"type": "movie", "title": "Glade Runner 2094", "year": 2022},
            ),  # Double year
            ("Micro.Maffia.s01.web.aac.x265-Tfoe{{Wollah}}", {"release_group": "Tfoe"}),  # Password in jobname
            ("No.Choking.Part.2.2008.360i-NotLOL", {"part": None, "title": "No Choking Part 2"}),  # Part property
            (
                "John.Hamburger.III.US.S01E01.OMG.WTF.BBQ.4320p.WEB.H265-HeliUM.mkv",
                {
                    "type": "episode",
                    "episode_title": "OMG WTF BBQ",
                    "screen_size": "4320p",
                    "title": "John Hamburger III",
                    "country": "US",
                },
            ),
            ("Test Movie 720p HDTV AAC x265 MYgroup-Sample", {"release_group": "MYgroup", "other": "Sample"}),
            ("Test Date Detection 22.07.14", {"date": datetime.date(2022, 7, 14)}),
            (
                "https://example.com/Some.Movie.2020.1080p.x264-GRP.nzb",
                {"type": "unknown"},
            ),  # Link to an NZB, when the pre-queue script refused the job
            (None, None),  # Jobname missing
            ("", None),
            (
                "[PrettyPlease] Who Cares S6 - 42 (720p) [1A2B3C4D]",
                {"season": 6, "episode": 42, "episode_title": None, "title": "Who Cares"},
            ),  # Anime
        ],
    )
    def test_guess_what(self, name, result):
        """Test guessing quirks"""
        if not result:
            # Bad input
            with pytest.raises(ValueError):
                guess = sorting.guess_what(name)
        else:
            guess = sorting.guess_what(name)
            for key, value in result.items():
                if value is None:
                    # Property should not exist in the guess
                    assert key not in guess
                else:
                    assert guess[key] == value

    @pytest.mark.parametrize("platform", ["linux", "macos", "win32"])
    @pytest.mark.parametrize(
        "path, result_unix, result_win",
        [
            ("/tmp/test.file", True, True),
            ("/boot", True, True),
            ("/y.e.p", True, True),
            ("/ok/", True, True),
            ("/this.is.a/full.path", True, True),
            ("f:\\e.txt", False, True),
            ("\\\\relative.path", False, True),
            ("Z:\\some\\thing", False, True),
            ("Bitte ein Bit", False, False),
            ("this/is/not/an/abs.path", False, False),
            ("this\\is\\not\\an\\abs.path", False, False),
            ("AAA", False, False),
            ("", False, False),
        ],
    )
    @pytest.mark.platform(lambda params: params["platform"])
    def test_is_full_path(self, platform, path, result_unix, result_win):
        def _func():
            result = result_win if sabnzbd.WINDOWS else result_unix
            assert sorting.is_full_path(path) == result

        _func()

    @pytest.mark.skipif(not sys.platform.startswith("win"), reason="Windows tests")
    @pytest.mark.parametrize(
        "path, result",
        [
            ("P:\\foo\\bar", "P:\\foo\\bar"),
            ("FOO\\bar\\", "FOO\\bar"),
            ("foo\\_bar_", "foo\\bar"),
            ("foo\\__bar", "foo\\bar"),
            ("foo\\bar__", "foo\\bar"),
            ("foo\\ bar ", "foo\\bar"),
            ("foo\\  bar", "foo\\bar"),
            ("E:\\foo\\bar  _", "E:\\foo\\bar"),
            ("E:\\foo_\\_bar", "E:\\foo\\bar"),
            ("E:\\foo._\\bar", "E:\\foo\\bar"),
            (".foo\\bar", "foo\\bar"),  # Dots
            ("E:\\\\foo\\bar\\...", "E:\\foo\\bar"),
            ("E:\\foo_\\bar\\...", "E:\\foo\\bar"),
            ("\\\\some.path.\\foo\\_bar_", "\\\\some.path\\foo\\bar"),  # UNC
            (r"\\?\UNC\SRVR\SHR\__File.txt__", r"\\SRVR\SHR\File.txt"),
            ("F:\\.path.\\  more\\foo  bar ", "F:\\path\\more\\foo  bar"),  # Drive letter
            ("c:\\.path.\\  more\\foo  bar \\ ", "c:\\path\\more\\foo  bar"),
            ("c:\\foo_.\\bar", "c:\\foo\\bar"),  # The remainder are all regression tests
            ("c:\\foo_ _\\bar", "c:\\foo\\bar"),
            ("c:\\foo. _\\bar", "c:\\foo\\bar"),
            ("c:\\foo. .\\bar", "c:\\foo\\bar"),
            ("c:\\__\\foo\\bar", "c:\\foo\\bar"),  # No double \\\\ when an entire element is stripped
            ("c:\\...\\foobar", "c:\\foobar"),
            ("foo\\..\\_.._\\bar", "foo\\bar"),  # Never climb up
            ("..\\..\\foo", "foo"),
        ],
    )
    def test_strip_path_elements_win(self, path, result):
        def _func():
            assert sorting.strip_path_elements(path) == result

        _func()

    @pytest.mark.skipif(sys.platform.startswith("win"), reason="Unix tests")
    @pytest.mark.parametrize(
        "path, result",
        [
            ("/foo/bar", "/foo/bar"),
            ("FOO/bar/", "FOO/bar"),
            ("foo/_bar_", "foo/bar"),
            ("foo/__bar", "foo/bar"),
            ("foo/bar__", "foo/bar"),
            ("foo/ bar ", "foo/bar"),
            ("foo/  bar", "foo/bar"),
            ("/foo/bar  _", "/foo/bar"),
            ("/foo_/_bar", "/foo/bar"),
            ("/foo._/bar", "/foo./bar"),
            (".foo/bar", ".foo/bar"),  # Dots
            ("/foo/bar/...", "/foo/bar/..."),
            ("foo_\\bar\\...", "foo_\\bar\\..."),
            ("foo_./bar", "foo_./bar"),  # The remainder are all regression tests
            ("foo_ _/bar", "foo/bar"),
            ("foo. _/bar", "foo./bar"),
            ("foo. ./bar", "foo. ./bar"),
            ("/foo. ./bar", "/foo. ./bar"),
            ("/__/foo/bar", "/foo/bar"),  # No double // when an entire element is stripped
            ("foo/../_.._/./bar", "foo/bar"),  # Never climb up
            ("../../foo", "foo"),
            ("/foo/_.._/_.._/bar", "/foo/bar"),
        ],
    )
    def test_strip_path_elements_unix(self, path, result):
        def _func():
            assert sorting.strip_path_elements(path) == result

        _func()

    @pytest.mark.parametrize(
        "path, result",
        [
            ("/Foo/Bar", "/Foo/Bar"),  # Nothing to do
            ("/{Foo}/Bar", "/foo/Bar"),
            ("{/Foo/B}ar", "/foo/bar"),
            ("/{F}oo/B{AR}", "/foo/Bar"),  # Multiple
            ("/F{{O}O/{B}A}R", "/Foo/baR"),  # Multiple, overlapping
            ("/F}oo/B{ar", "/Foo/Bar"),  # Wrong order, no lowercasing should be done but { and } removed still
            ("", ""),
        ],
    )
    def test_to_lowercase(self, path, result):
        assert sorting.to_lowercase(path) == result

    @pytest.mark.parametrize(
        "word_input, one, two, result",
        [
            ("Law And Order", "And", "and", "Law and Order"),
            ("Me And You And Them", "And", "and", "Me and You and Them"),  # Multiple
            ("Tom And And Jerry", "And", "and", "Tom and and Jerry"),  # Multiple, adjacent
            ("Rocky Ii", "Ii", "II", "Rocky II"),  # End of the string
            ("Me-And-You (And Them)", "And", "and", "Me-and-You (and Them)"),  # Punctuation
            ("And Then There Were None", "And", "and", "And Then There Were None"),  # First word is left alone
            ("And Now And Then", "And", "and", "And Now and Then"),
            ("Amos And Andrew", "And", "and", "Amos and Andrew"),  # Only whole words
            ("Touched By An Angel", "An", "an", "Touched By an Angel"),
            ("I Am A Killer", "A", "a", "I Am a Killer"),
            ("One On One", "On", "on", "One on One"),
            ("Ivan Iv", "Iv", "IV", "Ivan IV"),
            ("Foo Bar", "And", "and", "Foo Bar"),  # Nothing to do
            ("", "And", "and", ""),
        ],
    )
    def test_replace_word(self, word_input, one, two, result):
        assert sorting.replace_word(word_input, one, two) == result

    @pytest.mark.parametrize(
        "path, result",
        [
            ("/Foo/Bar", False),
            ("", False),
            ("%fn", True),
            (".%ext", True),
            ("%fn.%ext", True),
            ("{%fn}", True),  # A single closing lowercase marker is allowed
            ("{.%ext}", True),
            ("%fn{}", False),  # But not the opening lowercase marker
            (".%ext{}", False),
            ("%fn}}", False),  # Nor multiple closing lowercase markers
            (".%ext}}", False),
            ("%ext.%fn", True),
            ("%ext", False),  # Missing dot
            ("%fn.ext", False),
            (".ext", False),
            (".fn", False),
        ],
    )
    def test_ends_in_file(self, path, result):
        assert sorting.ends_in_file(path) is result
        assert sorting.ends_in_file(os.path.join("/tmp", path)) is result  # Prepending makes no difference
        assert sorting.ends_in_file("foo.bar-" + path) is result
        assert sorting.ends_in_file(path + "-foo.bar") is False  # Appending does, obviously
        assert sorting.ends_in_file(os.path.join("/tmp", path + "-foo.bar")) is False

    @pytest.mark.parametrize(
        "filenames, expected",
        [
            ([], None),  # Empty input
            (["foo.bar"], None),  # Single file
            (["foo", "bar"], None),  # No multipart files, without extension
            (["foo.txt", "bar.txt"], None),  # No multipart files, with extension
            (["foobar.txt", "foobar.ini"], None),  # No multipart files, same basename, different extension
            (["INDICATOR1.txt", "INDICATOR1.ini"], None),  # No multipart files, same basename, different extension
            (["INDICATOR.txt1", "INDICATOR.txt2"], None),  # No multipart files, same basename, sequential extension
            (
                ["INDICATOR1.txt", "INDICATOR2.txt", "INDICATOR3.txt"],
                {"1": "INDICATOR1.txt", "2": "INDICATOR2.txt", "3": "INDICATOR3.txt"},
            ),  # Sequential basename, same extension
            (
                ["INDICATOR1.txt1", "INDICATOR2.txt2", "INDICATOR3.txt3"],
                {"1": "INDICATOR1.txt1", "2": "INDICATOR2.txt2", "3": "INDICATOR3.txt3"},
            ),  # Sequential basename, sequential extension
            (
                ["INDICATOR1.foo", "INDICATOR2.bar", "INDICATOR3.!!!"],
                {"1": "INDICATOR1.foo", "2": "INDICATOR2.bar", "3": "INDICATOR3.!!!"},
            ),  # Sequential basename, different extension
            (
                ["foo-INDICATOR1.txt", "foo-INDICATOR2.txt"],
                {"1": "foo-INDICATOR1.txt", "2": "foo-INDICATOR2.txt"},
            ),  # Appended multipart indicator
            (["foo-INDICATOR1.txt1", "foo-INDICATOR2.txt2"], {"1": "foo-INDICATOR1.txt1", "2": "foo-INDICATOR2.txt2"}),
            (["foo-INDICATOR1.foo", "foo-INDICATOR2.bar"], {"1": "foo-INDICATOR1.foo", "2": "foo-INDICATOR2.bar"}),
            (
                ["INDICATOR1-bar.txt", "INDICATOR2-bar.txt"],
                {"1": "INDICATOR1-bar.txt", "2": "INDICATOR2-bar.txt"},
            ),  # Prepended multipart indicator
            (["INDICATOR1-bar.txt1", "INDICATOR2-bar.txt2"], {"1": "INDICATOR1-bar.txt1", "2": "INDICATOR2-bar.txt2"}),
            (["INDICATOR1-bar.foo", "INDICATOR2-bar.bar"], {"1": "INDICATOR1-bar.foo", "2": "INDICATOR2-bar.bar"}),
            (["foo-INDICATOR1.txt", "foo-INDICATOR1.txt"], None),  # Appended multipart indicator, duplicate key
            (["foo-INDICATOR1.txt1", "foo-INDICATOR1.txt2"], None),
            (["foo-INDICATOR1.foo", "foo-INDICATOR1.bar"], None),
            (["INDICATOR1-bar.txt", "INDICATOR1-bar.txt"], None),  # Prepended multipart indicator, duplicate key
            (["INDICATOR1-bar.txt1", "INDICATOR1-bar.txt2"], None),
            (["INDICATOR1-bar.foo", "INDICATOR1-bar.bar"], None),
            (["foo-INDICATOR1.txt", "foo-INDICATOR3.txt"], None),  # Appended multipart indicator, non-sequential keys
            (["foo-INDICATOR4.txt1", "foo-INDICATOR1.txt2"], None),
            (["foo-INDICATOR5.foo", "foo-INDICATOR8.bar"], None),
            (["INDICATOR4-bar.txt", "INDICATOR1-bar.txt"], None),  # Prepended multipart indicator, non-sequential keys
            (["INDICATOR7-bar.txt1", "INDICATOR1-bar.txt2"], None),
            (["INDICATOR9-bar.foo", "INDICATOR1-bar.bar"], None),
        ],
    )
    def test_check_for_multiple(self, filenames, expected):
        for extra_file, indicator in product(
            [None, "Setup.exe", "cd1cd2cd3.cda"],
            ["", "cd", "cd ", " cd", " cd ", "CD", "part", "diskette", "floppy "],
        ):
            # Replace indicators in both function input and expected result
            files = [f.replace("INDICATOR", indicator) for f in filenames]
            result = None
            # Only expect a result for known indicators
            if expected and indicator.strip().lower() in GUESSIT_PART_INDICATORS:
                result = {k: v.replace("INDICATOR", indicator) for k, v in expected.items()}
            # Insert noise
            if extra_file:
                if len(files) > 0:
                    # Never insert at the start as that can have decisive influence on the test result
                    files.insert(randint(1, len(files)), extra_file)
                else:
                    files.append(extra_file)

            assert sorting.check_for_multiple(files) == result, files

    @pytest.mark.parametrize(
        "sort_string, job_name, multipart_label, result",
        [
            ("", "", "", None),  # Empty sort_string and job_name
            ("AAA", "", "", None),  # Empty job_name
            ("", "BBB", "", None),  # Empty sort_string
            ("%y/%r/%sn", "SABnzbd.ftw.2023.divx.480i-Team", "", "2023/480i/Sabnzbd Ftw/"),
            ("%y/%r/%sn.%ext", "SABnzbd.ftw.2023.divx.480i-Team", "", "2023/480i/Sabnzbd Ftw.ext"),
            ("{%s.n.%y.%r}-%GI<release_group>", "SABnzbd.ftw.2023.divx.480i-Team", "", "sabnzbd.ftw.2023.480i-Team/"),
            (
                "%s_n_%y_%r_%GI<release_group>_%1.%ext",
                "SABnzbd.ftw.2023.divx.480i-Team",
                "cd%1",
                "Sabnzbd_Ftw_2023_480i_Team_cd1.ext",
            ),
            (
                "{%s.n.%y.%r}-%GI<release_group>/%fn",
                "SABnzbd.ftw.2023.divx.480i-Team",
                "",
                "sabnzbd.ftw.2023.480i-Team/Original Filename.ext",
            ),
            ("%dn_%1.%ext", "SABnzbd.ftw.2023.divx.480i-Team", "cd%1", "SABnzbd.ftw.2023.divx.480i-Team_cd1.ext"),
            ("%sn", "John.Hamburger.III.US.S01E01.720p-Team", "", "John Hamburger III US/"),
            ("%sn/Season %s", "Touched.By.An.Angel.S01E02.720p-Team", "", "Touched By an Angel/Season 1/"),
            ("%s.n.(%y)", "Once.Upon.A.Time.In.America.1984.1080p-Team", "", "Once.Upon.a.Time.In.America.(1984)/"),
            ("%s_n_(%y)", "Amos.And.Andrew.1993.720p-Team", "", "Amos_and_Andrew_(1993)/"),
        ],
    )
    def test_eval_sort(self, sort_string, job_name, multipart_label, result):
        if sabnzbd.WINDOWS and result:
            result = result.replace("/", "\\")
        assert sorting.eval_sort(sort_string, job_name, multipart_label) == result

    @staticmethod
    def _tree(folder) -> list[str]:
        """Every file and empty folder"""
        return sorted(
            os.path.relpath(root, folder).replace(os.sep, "/") + "/" + name
            for root, dirs, files in os.walk(folder)
            for name in files + [d for d in dirs if not os.listdir(os.path.join(root, d))]
        )

    def test_move_to_parent_directory(self, tmp_path, monkeypatch):
        for case, move_works, folder, result, moved, tree in (
            # Only the job file moves, and the folder it was in is removed
            ("moved", True, "DIR", ".", "DIR/FILE", ["./other.file", "DIR/FILE", "TEST/EMPTY", "TEST/other.file"]),
            *(
                (
                    folder,
                    True,
                    folder,
                    "TEST",
                    f"TEST/{folder}/FILE",
                    sorted(["./other.file", "TEST/EMPTY", f"TEST/{folder}/FILE", "TEST/other.file"]),
                )
                for folder in ("VIDEO_TS", "AUDIO_TS", "BDMV")
            ),
            (
                "failed",
                False,
                "DIR",
                ".",
                "TEST/DIR/FILE",
                ["./other.file", "TEST/DIR/FILE", "TEST/EMPTY", "TEST/other.file"],
            ),
        ):
            base = os.path.join(tmp_path, case)
            os.makedirs(os.path.join(base, "TEST", "EMPTY"))
            outside = create_file(os.path.join(base, "other.file"))
            create_file(os.path.join(base, "TEST", "other.file"))
            file = create_file(os.path.join(base, "TEST", folder, "FILE"))
            with monkeypatch.context() as patch:
                if not move_works:
                    patch.setattr(sorting, "move_to_path", lambda path, new_path, root: (False, None))
                path, ok, files = sorting.move_to_parent_directory(os.path.join(base, "TEST"), [outside, file])
            assert path == os.path.normpath(os.path.join(base, result)), case
            assert ok is move_works, case
            assert files == [outside, os.path.join(base, *moved.split("/"))], case
            assert self._tree(base) == tree, case

    def test_has_absolute_sort_string(self):
        for sort_string, absolute in (("/Media/%t", True), ("\\Media\\%t", True), ("%t/%s", False), ("", False)):
            sorter = sorting.BasicAnalyzer("Show.S01E02")
            sorter.sort_string = sort_string
            assert sorter.has_absolute_sort_string() is absolute, sort_string


class TestSortingSorter:
    @pytest.mark.parametrize(
        "s_class, jobname, sort_string, result_path, result_setname",
        [
            (
                "date",
                "My.EveryDay.Show.20210203.Great.Success.1080p.aac.hdtv-mygrp.mkv",
                "%y-%0m/%t - %y-%0m-%0d - %desc.%ext",
                "2021-02",
                "My EveryDay Show - 2021-02-03 - Great Success",
            ),
            (
                "date",
                "My.EveryDay.Show.20210606.Greater.Successes.2160p.dts.bluray-mygrp.mkv",
                "%y-%m/%t - %y-%m-%d - %desc.%ext",
                "2021-6",
                "My EveryDay Show - 2021-6-6 - Greater Successes",
            ),
            (
                "date",
                "ME!.1999.12.31.720p.hd-tv",
                "{%t}/%0decade_%r/%t - %y-%0m-%0d.%ext",
                "me!/1990_720p",
                "ME! - 1999-12-31",
            ),
            (
                "date",
                "2000 A.D. 28-01-2000 360i dvd-r.avi",
                "%y/%0m/%0d/%r.%dn.%ext",
                "2000/01/28",
                "360i.2000 A.D. 28-01-2000 360i dvd-r.avi",
            ),
            ("date", "Allo_Allo_07-SEP-1984", "%y/%0m/%0d/%.t.%ext", "1984/09/07", "Allo.Allo"),
            (
                "date",
                "www.example.org Allo_Allo_07-SEP-1984",
                "%GI<website>/%GI<nonexistent>/%y/%0m/%0d/%.t%GI<audio_codec>.%ext",
                "www.example.org/1984/09/07",
                "Allo.Allo",
            ),
            (
                "tv",
                "onslow.goes.to.university.s06e66-grp.mkv",
                "%sn/Season %s/%sn - %sx%0e - %en.%ext",
                "Onslow Goes To University/Season 6",
                "Onslow Goes To University - 6x66 - grp",
            ),
            (
                "unknown",
                "rose's_BEAUTY_parlour",
                "%sn/S%0sE%0e - %en/%sn - S%0sE%0e - %en.%ext",
                "Rose's Beauty Parlour/SE -",  # Season used to default to '1' if missing, episode never did
                "Rose's Beauty Parlour - SE -",
            ),
            (
                "tv",
                "Cooking with Hyacinth S01E13 Biscuits 2160p DD5.1 Cookies",
                "{%s.N}/%sx%0e - %en/%s_N - %0sx%0e - %en (%r).%ext",
                "cooking.with.hyacinth/1x13 - Biscuits",
                "Cooking_with_Hyacinth - 01x13 - Biscuits (2160p)",
            ),
            (
                "tv",
                "Daisy _ (1987) _ S01E02 _ 480i.avi",
                "%dn.%ext",
                "",
                "Daisy _ (1987) _ S01E02 _ 480i.avi",
            ),
            (
                "tv",
                "Bruce.and.Violet.S126E202.Oh.Dear.Benz.4320p.mkv",
                "%sn/Season W%s/W%0e_%desc.%ext",
                "Bruce and Violet/Season W126",
                "W202",
            ),  # %desc should be stripped, season and episode numbers >=100 handled correctly, and "and" remain lowercase
            (
                "tv",
                "[www.sabnzbd.org]Candle.Light.Dinners.S02E13.Elite.Soups.dts.hvec-NZBLuv.mkv",
                "%s.N.S%0sE%0e.(%e.n).%G.I<audio_codec>.%GI<website>-%GI<release_group>.%ext",
                "",
                "Candle.Light.Dinners.S02E13.(Elite.Soups).DTS.www.sabnzbd.org-hvec-NZBLuv",
            ),  # GI<property>
            (
                "tv",
                "Candle.Light.Dinners.S02E13.DD+5.1.x265.Hi10-NZBLuv.mkv",
                "%s_N_S%0sE%0e_%G_I<video_codec>_%G.I<color_depth>_%G_I<audio_codec>.%ext",
                "",
                "Candle_Light_Dinners_S02E13_H.265_10-bit_Dolby_Digital_Plus",
            ),  # GI<property> with spacer
            (
                "movie",
                "Pantomimes.Lumineuses.1982.2160p.WEB-DL.DDP5.1.H.264-TheOpt.mkv",
                "%r/%year/%title-%G.I<release_group>.%ext",
                "2160p/1982",
                "Pantomimes Lumineuses-TheOpt",
            ),
            (
                "movie",
                "The Lucky Dog 1921 540i Tape ac3 mono-LnH proof sample.avi",
                "%year/%_t-%G.I<other>.%ext",
                "1921",
                "The_Lucky_Dog-Proof-Sample",
            ),
            (
                "movie",
                "Kid_Auto_Races_at_Venice_[2014]",
                "%0decades/%y_%_t",
                "2010s/2014_Kid_Auto_Races_at_Venice",
                "",
            ),
        ],
    )
    def test_sorter_get_final_path(self, s_class, jobname, sort_string, result_path, result_setname):
        """Test the final path of the Sorter class"""
        types = {"tv": 1, "date": 2, "movie": 3, "unknown": 4}
        own_type = types.pop(s_class)
        path = os.path.abspath("sorted")
        for is_active, category, sort_types, applies in (
            (1, "sortme", [], True),
            (1, "SortMe", [0], True),
            (1, "*", [own_type], True),
            (1, "sortme", [*types.values()], False),
            (1, "nosort", [], False),
            (1, None, [], False),
            (0, "sortme", [], False),
        ):
            case = (is_active, category, sort_types)
            sorter = make_sorter(
                jobname, path, sort_string, category, is_active=is_active, sort_types=sort_types, cats=["*", "sortme"]
            )
            expected = result_path if applies else jobname
            assert sorter.get_final_path() == os.path.join(path, *expected.split("/")), case
            assert sorter.filename_set == (result_setname if applies else ""), case

    def test_sorter_rename(self, tmp_path, caplog):
        """Without a season pack only the largest file is renamed, or all files that are numbered"""
        tv = ("Simulated.Job.S01E02.2160p.Web.x264-SAB", "%r/%sn s%0se%0e.%ext", "")
        movie = ("Simulated.Job.2021.2160p.Web.x264-SAB", "%y_%.title.%r.%ext", " CD%1")
        date = ("Simulated.Job.2020-02-29.2160p.Web.x264-SAB", "%y/%0m/%.t-%GI<release_group>.%ext", "")
        for case, (job, files, result) in enumerate(
            (
                (tv, {"a.mkv": 600}, ["Simulated Job s01e02.mkv"]),
                (date, {"a.data": 600, "b.data": 700}, ["Simulated.Job-SAB.data", "a.data"]),
                (movie, {"a.mkv": 700, "b.mkv": 600}, ["2021_Simulated.Job.2160p.mkv", "b.mkv"]),
                (
                    movie,
                    {"x.CD1.mkv": 600, "x.CD2.mkv": 700},
                    ["2021_Simulated.Job.2160p CD1.mkv", "2021_Simulated.Job.2160p CD2.mkv"],
                ),
                # No label for the numbered files
                (tv, {"x.CD1.mkv": 600, "x.CD2.mkv": 700}, ["Simulated Job s01e02.mkv", "x.CD1.mkv"]),
                # Files of another type get the same name, whatever their size
                (tv, {"a.mkv": 600, "b.srt": 10}, ["Simulated Job s01e02.mkv", "Simulated Job s01e02.srt"]),
                # Too small, part of a DVD, a sample
                (tv, {"a.mkv": 511}, ["a.mkv"]),
                (tv, {"a.vob": 600}, ["a.vob"]),
                (tv, {"a.mkv": 600, "b-sample.mkv": 700}, ["Simulated Job s01e02.mkv", "b-sample.mkv"]),
                # Never replace a file
                (tv, {"Simulated Job s01e02.mkv": 600, "b.mkv": 700}, ["Simulated Job s01e02.mkv", "b.mkv"]),
                # The sort string does not rename files
                ((tv[0], "%r/%sn s%0se%0e", ""), {"a.mkv": 600}, ["a.mkv"]),
            )
        ):
            job_name, sort_string, label = job
            self._rename(tmp_path / str(case), job_name, sort_string, files, result, label=label)
        assert "Failed to rename" not in caplog.text

    @staticmethod
    def _rename(complete_dir, job_name, sort_string, files, result, label="", season_pack=(False, False), left=()):
        """Rename the files (name: size) of a job, of which those in `left` do not belong to it"""
        job_dir = os.path.join(complete_dir, job_name)
        paths = [create_file(os.path.join(job_dir, name), b"x" * size) for name, size in files.items()]
        for name in left:
            create_file(os.path.join(job_dir, name))

        sorter = make_sorter(job_name, job_dir, sort_string, label=label)
        assert sorter.is_season_pack is season_pack[0], (job_name, sort_string)
        sorter.get_final_path()
        assert sorter.is_season_pack is season_pack[1], (job_name, sort_string)
        dest, ok, final_files = sorter.rename(paths, job_dir)

        assert (dest, ok) == (os.fspath(complete_dir), True)
        assert sorted(os.path.relpath(file, dest) for file in final_files) == sorted(result), (sort_string, files)
        # The folder of the job is only removed when it is empty
        assert sorted(os.listdir(dest)) == sorted([*result, job_name] if left else result), (sort_string, files)
        assert not left or os.listdir(job_dir) == left, (sort_string, files)

    def test_sorter_type(self):
        """Check if the sorter gets the type right"""
        for job_name, result in (
            ("OGEL.NinjaGo.Masters.of.Jinspitzu.S13.1080p.CN.WEB-DL.AAC2.0.H.264", "tv"),
            (
                "The.Hunt.for.Blue.November.1990.NORDiC.REMUX.2160p.DV.HDR.UHD-BluRay.HEVC.TrueHD.5.1-SLoWGoaTS",
                "movie",
            ),
            ("가요무대.1985-11-18.480p.Sat.KorSub", "date"),
            ("Virus.cmd", "unknown"),
            ("SABnzbd 0.3.9 LeadyNas Mono (incl. Python2.3).pkg", "unknown"),
        ):
            assert make_sorter(job_name, "", "test").type == result, job_name
            assert sorting.BasicAnalyzer(job_name).type == result, job_name

    @pytest.mark.parametrize(
        "name, result",
        [
            ("Undrinkable.2010.PROPER", True),
            ("Undrinkable.2010.EXTENDED.DVDRip.XviD-MoveIt", False),
            ("The.Choir.S01E02.The.Details.AC3.DVDRip.XviD-AD1100", False),
            ("The.Choir.S01E02.The.Real.Details.AC3.DVDRip.XviD-AD1100", False),
            ("The.Choir.S01E02.The.Details.REAL.AC3.DVDRip.XviD-AD1100", True),
            ("real.steal.2011.dvdrip.xvid.ac3-4lt1n", False),
            ("The.Stalking.Mad.S88E01.repack.ReaL.PROPER.CONVERT.1080p.WEB.h265-BTS", True),
            ("The.Stalking.Mad.S88E01.CONVERT.1080p.WEB.h265-BTS", False),
        ],
    )
    def test_sorter_is_proper(self, name, result):
        """Test the is_proper method of the Sorter class"""
        sorter = sorting.Sorter.__new__(sorting.Sorter)  # Skip __init__
        sorter.guess = sorting.guess_what(name)
        assert sorter.is_proper() is result

    def test_sorter_get_values(self):
        """Every number also has a variant with a leading zero, and the year has its decade"""
        names = ("year", "decade", "decade_two", "month", "month_two", "day", "day_two", "resolution")
        names += ("season_num", "season_num_alt", "episode_num", "episode_num_alt")
        no_date = ("",) * 7
        for name, *expected in (
            ("Undrinkable.2010.EXTENDED.DVDRip.XviD-MoveIt", "2010", "10", "2010", *("",) * 9),
            ("The.Choir.S01E02.The.Details.REAL.AC3.DVDRip.XviD-AD1100", *no_date, "", "1", "01", "2", "02"),
            # Numerical title
            ("666.2000.dvdrip.xvid.ac3-4lt1n", "2000", "00", "2000", *("",) * 9),
            ("The.Stalking.Mad.S09E876.CONVERT.1080p.WEB.h265-BTS", *no_date, "1080p", "9", "09", "876", "876"),
            (
                "The.Stalking.Mad.1999.S88E01.repack.ReaL.PROPER.CONVERT.1080p.WEB.h265-BTS",
                *("1999", "90", "1990", "", "", "", "", "1080p", "88", "88", "1", "01"),
            ),
            ("The.Walking.Sad.S03E04E05E08.1080p.WEB.h265-BTS", *no_date, "1080p", "3", "03", "4-5-8", "04-05-08"),
            # Without a season it is the first
            ("The.Walking.Sad.E16.1080p.WEB.h265-BTS", *no_date, "1080p", "1", "01", "16", "16"),
            ("The.Walking.Sad.E05E08.2160p.UHD.WEB.h265-BTS", *no_date, "2160p", "1", "01", "5-8", "05-08"),
            ("The.Balking.Fat.S11.4k.WEB.h265-BTS", *no_date, "2160p", "11", "11", "", ""),
            (
                "가요무대.1985-11-08.480p.Sat.KorSub",
                *("1985", "80", "1980", "11", "11", "8", "08", "480p", "", "", "", ""),
            ),
        ):
            info = sorting.BasicAnalyzer(name).info
            assert [info[key] for key in names] == expected, name

    def test_sorter_rename_with_season_packs(self, tmp_path):
        """Every file with an episode number is renamed, with the season from the name of the job"""
        sort_string = "s%0se%0e_in_%r.%ext"
        pack, no_pack, cancelled = (True, True), (False, False), (True, False)
        numbered = ["myfiles.1x01.mkv", "myfiles.1x02.mkv", "myfiles.1x03.mkv"]
        other_season = ["myfiles.9x21.mkv", "myfiles.9x22.mkv"]
        episodes = ["myfiles.E01.mkv", "myfiles.E07-09.mkv", "myfiles.E04-E05.mkv"]
        no_episodes = ["myfiles a.mkv", "myfiles b.mkv"]
        for case, (job, sort_string, files, season_pack, result) in enumerate(
            (
                (
                    "S01",
                    sort_string,
                    numbered,
                    pack,
                    ["s01e01_in_2160p.mkv", "s01e02_in_2160p.mkv", "s01e03_in_2160p.mkv"],
                ),
                ("S05", sort_string, other_season, pack, ["s05e21_in_2160p.mkv", "s05e22_in_2160p.mkv"]),
                (
                    "S05",
                    sort_string,
                    episodes,
                    pack,
                    ["s05e01_in_2160p.mkv", "s05e07-08-09_in_2160p.mkv", "s05e04-05_in_2160p.mkv"],
                ),
                (
                    "S05",
                    "s%se%e_in_%r.%ext",
                    episodes,
                    pack,
                    ["s5e1_in_2160p.mkv", "s5e7-8-9_in_2160p.mkv", "s5e4-5_in_2160p.mkv"],
                ),
                (
                    "S01",
                    "{%sn} s%0se%0e.%ext",
                    ["a_S01E01_b", "a S01E02 b"],
                    pack,
                    ["my files s01e01", "my files s01e02"],
                ),
                # A file without an episode number keeps its name, any number is accepted
                (
                    "S01",
                    sort_string,
                    [*other_season, "foo.bar"],
                    pack,
                    ["s01e21_in_2160p.mkv", "s01e22_in_2160p.mkv", "foo.bar"],
                ),
                (
                    "S01",
                    sort_string,
                    [*other_season, "foo Episode 666.bar"],
                    pack,
                    ["s01e21_in_2160p.mkv", "s01e22_in_2160p.mkv", "s01e666_in_2160p.bar"],
                ),
                # Small files go along with the episode of the same name
                (
                    "S01",
                    sort_string,
                    [*other_season, "myfiles.9x22.nfo"],
                    pack,
                    ["s01e21_in_2160p.mkv", "s01e22_in_2160p.mkv", "s01e22_in_2160p.nfo"],
                ),
                # Also if the name looks like a pattern, but not those of episode 10 for episode 1
                (
                    "S01",
                    "{%sn} s%0se%0e.%ext",
                    ["[Grp] x 1x1.mkv", "[Grp] x 1x2.mkv", "[Grp] x 1x1.en.nfo", "[Grp] x 1x10.nfo"],
                    pack,
                    ["my files s01e01.mkv", "my files s01e02.mkv", "my files s01e01.en.nfo", "[Grp] x 1x10.nfo"],
                ),
                # Never replace a file
                (
                    "S01",
                    "s%0se%0e.%ext",
                    ["x.1x01.mkv", "y.1x01.mkv", "x.1x01.nfo", "y.1x01.nfo"],
                    pack,
                    ["s01e01.mkv", "s01e01.1.mkv", "s01e01.nfo", "s01e01.1.nfo"],
                ),
                (
                    "S01",
                    "s%0se%0e.%ext",
                    ["x.1x01.mkv", "x.1x02.mkv", "x.1x01.nfo", "s01e01.nfo"],
                    pack,
                    ["s01e01.mkv", "s01e02.mkv", "s01e01.1.nfo", "s01e01.nfo"],
                ),
                (
                    "S01",
                    "s%0se%0e.%ext",
                    ["S01E01.mkv", "x.1x02.mkv", "S01E01.nfo"],
                    pack,
                    ["s01e01.mkv", "s01e02.mkv", "s01e01.nfo"],
                ),
                # The sort string does not rename files
                ("S01", "s%0se%0e_in_%r", numbered, cancelled, numbered),
                # Only the largest file is renamed when nothing tells the episodes apart
                ("S03", "%sn.%ext", other_season, cancelled, ["My Files.mkv", "myfiles.9x22.mkv"]),
                ("S03", sort_string, no_episodes, pack, ["s03e_in_2160p.mkv", "myfiles b.mkv"]),
                # No season, or more than one, in the name of the job
                ("2160p", sort_string, other_season, no_pack, ["se_in_2160p.mkv", "myfiles.9x22.mkv"]),
                ("S01-S03", sort_string, other_season, no_pack, ["s01-02-03e_in_2160p.mkv", "myfiles.9x22.mkv"]),
            )
        ):
            sizes = {name: 10 if name.endswith(".nfo") else 1000 - index for index, name in enumerate(files)}
            # Has the name of an episode, but is not part of the job
            left = ["myfiles.9x22.txt"]
            self._rename(
                tmp_path / str(case),
                f"My.Files.{job}.4k-SABnzbd",
                sort_string,
                sizes,
                result,
                season_pack=season_pack,
                left=left,
            )

    @pytest.mark.config({"sanitize_safe": True})
    def test_season_pack_never_replaces_a_sanitized_name(self, tmp_path):
        self._rename(
            tmp_path / "pack",
            "My.Files.S01.4k-SABnzbd",
            "s%0se%0e?.%ext",
            {"x.1x01.mkv": 1000, "y.1x01.mkv": 999},
            ["s01e01_.mkv", "s01e01_.1.mkv"],
            season_pack=(True, True),
        )

    def test_season_sorting_can_be_disabled(self):
        for enabled in (True, False):
            sabnzbd.cfg.enable_season_sorting.set(enabled)
            assert make_sorter("My.Files.S01.4k-SABnzbd", "", "s%0se%0e.%ext").is_season_pack is enabled
