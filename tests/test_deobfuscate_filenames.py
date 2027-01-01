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
Testing SABnzbd deobfuscate module
"""

import os
import shutil
from pathlib import Path

from sabnzbd.deobfuscate_filenames import (
    decode_par2,
    is_probably_obfuscated,
    deobfuscate,
    recover_par2_names,
    get_biggest_file,
    deobfuscate_subtitles,
)
from tests.testhelper import SAB_DATA_DIR, make_mock_nzo

JOB = "My Important Download 2020"
OBFUSCATED = "599c1c9e2bdfb5114044bf25152b7eaa"


def make_files(directory: Path, sizes: dict[str, int]) -> list[str]:
    """Create files of the given sizes, returns their full paths"""
    paths = [directory / name for name in sizes]
    for path, size in zip(paths, sizes.values()):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes(size))
    return [str(path) for path in paths]


def files_in(directory: Path) -> dict[str, int]:
    """The size of every file below a directory, by relative path"""
    return {path.relative_to(directory).as_posix(): path.stat().st_size for path in directory.rglob("*.*")}


class TestDeobfuscateFinalResult:
    def test_is_probably_obfuscated(self):
        for name in (
            OBFUSCATED + ".mkv",
            "/my/blabla/directory/stuff/" + OBFUSCATED + ".mkv",
            "/my/blabla/directory/A Directory Should Not Count 2020/" + OBFUSCATED + ".mkv",
            "/my/blabla/directory/stuff/afgm.avi",
            "/my/blabla/directory/stuff/afgm2020.avi",
            "MUGNjK3zi65TtN.mkv",
            "T306077.avi",
            "bar10nmbkkjjdfr.mkv",
            "4rFF-fdtd480p.bin",
            "e0nFmxBNTprpbQiVQ44WeEwSrBkLlJ7IgaSj3uzFu455FVYG3q.bin",
            "e0nFmxBNTprpbQiVQ44WeEwSrBkLlJ7IgaSj3uzFu455FVYG3q",
            "greatdistro.iso",
            "my.download.2020",
            "abc.xyz.a4c567edbcbf27.BLA",
            "abc.xyz.iso",
            "0675e29e9abfd2.f7d069dab0b853283cc1b069a25f82.6547",
            "[BlaBla] something [More] something b2.bef89a622e4a23f07b0d3757ad5e8a.a0 [Brrr]",
        ):
            assert is_probably_obfuscated(name), name

        for name in (
            "/my/blabla/directory/stuff/My Favorite Distro S03E04.iso",
            "/my/blabla/directory/stuff/Great Distro (2020).iso",
            "ubuntu.2004.iso",
            "/my/blabla/directory/stuff/GreatDistro2020.iso",
            "Catullus.avi",
            "Der.Mechaniker.HDRip.XviD-SG.avi",
            "Bonjour.1969.FRENCH.BRRiP.XviD.AC3-HuSh.avi",
            "Bonjour.1969.avi",
            "This That S01E11",
            "This_That_S01E11",
            "this_that_S01E11",
            "My.Download.2020",
            "this_that_there_here.avi",
            "The.DISTRO.iso",
            "Lorem Ipsum.avi",
            "Lorem Ipsum",
        ):
            assert not is_probably_obfuscated(name), name

    def test_deobfuscate(self, tmp_path):
        for case, files, not_listed, expected in (
            ("one small file", {"blabla.txt": 10}, {}, {JOB + ".txt": 10}),
            (
                "files named like the biggest one follow it",
                {"myiso.iso": 9000, "myiso.srt": 10, "myiso-sample.iso": 20, "something.txt": 30},
                {},
                {JOB + ".iso": 9000, JOB + ".srt": 10, JOB + "-sample.iso": 20, "something.txt": 30},
            ),
            (
                "only the biggest file",
                {OBFUSCATED + ".bin": 9000, "222c1c9e2bdfb5114044bf25152b7eaa.bin": 10},
                {"333c1c9e2bdfb5114044bf25152b7eaa.bin": 9000},
                {JOB + ".bin": 9000, "222c1c9e2bdfb5114044bf25152b7eaa.bin": 10},
            ),
            ("in a subfolder", {"a/b/" + OBFUSCATED + ".bin": 10}, {}, {"a/b/" + JOB + ".bin": 10}),
            ("the new name is taken", {"blabla.txt": 10}, {JOB + ".txt": 20}, {JOB + ".1.txt": 10}),
            ("no biggest file", {"a.bin": 10, "b.bin": 11, "c.bin": 12}, {}, {"a.bin": 10, "b.bin": 11, "c.bin": 12}),
            ("a clear name", {"Great Distro 2020.iso": 10}, {}, {"Great Distro 2020.iso": 10}),
            ("an excluded extension", {OBFUSCATED + ".rar": 10}, {}, {OBFUSCATED + ".rar": 10}),
            ("a DVD", {"VIDEO_TS/" + OBFUSCATED + ".bin": 10}, {}, {"VIDEO_TS/" + OBFUSCATED + ".bin": 10}),
        ):
            directory = tmp_path / case
            filelist = make_files(directory, files)
            make_files(directory, not_listed)

            result = deobfuscate(make_mock_nzo(), filelist, JOB)

            assert files_in(directory) == expected | not_listed, case
            assert sorted(result) == sorted(str(directory / name) for name in expected), case

    def test_deobfuscate_ignores_missing_files_and_folders(self, tmp_path):
        folder = tmp_path / (OBFUSCATED + ".bin")
        folder.mkdir()
        assert deobfuscate(make_mock_nzo(), [str(tmp_path / "notthere.bin"), str(folder)], JOB) == []
        assert folder.is_dir()

    def test_decode_par2_uses_the_first_16k(self, tmp_path):
        source = os.path.join(SAB_DATA_DIR, "par2repair", "filejoin")
        with open(tmp_path / OBFUSCATED, "wb") as joined:
            for part in range(1, 12):
                with open(os.path.join(source, "par2test.bin.%03d" % part), "rb") as split_file:
                    joined.write(split_file.read())
        parfile = shutil.copy(os.path.join(source, "par2test.bin.par2"), tmp_path)
        assert decode_par2(parfile) == [str(tmp_path / "par2test.bin")]

    def test_recover_par2_names(self, tmp_path):
        for case, existing, recovered in (
            ("free", {}, "random.bin"),
            ("taken", {"random.bin": 20}, "random.1.bin"),
        ):
            directory = tmp_path / case
            shutil.copytree(os.path.join(SAB_DATA_DIR, "deobfuscate_filenames"), directory)
            filelist = [str(path) for path in directory.iterdir()]
            size = (directory / "E0CcYdGDFbeCAsT3LoID").stat().st_size
            make_files(directory, existing)

            result = recover_par2_names(filelist)

            assert sorted(result) == sorted([str(directory / "rename.par2"), str(directory / recovered)]), case
            assert not (directory / "E0CcYdGDFbeCAsT3LoID").exists(), case
            assert (directory / recovered).stat().st_size == size, case
            for name in existing:
                assert (directory / name).stat().st_size == existing[name], case

    def test_get_biggest_file(self, tmp_path):
        small, big, small2 = make_files(tmp_path, {"AAAA.bin": 10, "KKKK.bin": 100, "LLLL.bin": 10})
        assert not get_biggest_file([])
        assert get_biggest_file([small]) == small
        assert not get_biggest_file([small, small2])
        assert get_biggest_file([small, small2, big]) == big

    def test_deobfuscate_subtitles(self, tmp_path):
        filelist = make_files(tmp_path, {"bigfile.avi": 9000, "bigfile.srt": 10, "dut.srt": 20, "readme.txt": 30})
        renamed = {"bigfile.avi": 9000, "bigfile.srt": 10, "bigfile.dut.srt": 20, "readme.txt": 30}

        # The second time all names are already correct
        for _ in range(2):
            deobfuscate_subtitles(make_mock_nzo(), filelist)
            assert files_in(tmp_path) == renamed
            assert filelist == [str(tmp_path / name) for name in renamed]
