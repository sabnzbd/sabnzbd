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

import hashlib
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


def rename_in_par2(parfile: Path, old: bytes, new: bytes):
    """Replace a name of the same length in a par2 file and update the packet checksums"""
    data = parfile.read_bytes().replace(old, new)
    packets = []
    while data:
        length = int.from_bytes(data[8:16], "little")
        packets += [data[:16], hashlib.md5(data[32:length]).digest(), data[32:length]]
        data = data[length:]
    parfile.write_bytes(b"".join(packets))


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
            "",
            "folder/",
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
                "only names that continue after a separator",
                {"a.mkv": 9000, "a_2.jpg": 10, "art.jpg": 20, "a1.jpg": 30},
                {},
                {JOB + ".mkv": 9000, JOB + "_2.jpg": 10, "art.jpg": 20, "a1.jpg": 30},
            ),
            (
                "folders named like the biggest file",
                {OBFUSCATED + ".mkv": 9000, OBFUSCATED + "/sub.srt": 10, OBFUSCATED + "-sample/a.mkv": 20},
                {},
                {JOB + ".mkv": 9000, OBFUSCATED + "/sub.srt": 10, OBFUSCATED + "-sample/a.mkv": 20},
            ),
            ("an empty file", {OBFUSCATED + ".mkv": 9000, "info.nfo": 0}, {}, {JOB + ".mkv": 9000, "info.nfo": 0}),
            (
                "only the biggest file",
                {OBFUSCATED + ".bin": 9000, "222c1c9e2bdfb5114044bf25152b7eaa.bin": 10},
                {"333c1c9e2bdfb5114044bf25152b7eaa.bin": 9000},
                {JOB + ".bin": 9000, "222c1c9e2bdfb5114044bf25152b7eaa.bin": 10},
            ),
            (
                "the same name in a subfolder",
                {OBFUSCATED + ".mkv": 9000, "Subs/" + OBFUSCATED + ".srt": 10},
                {},
                {JOB + ".mkv": 9000, "Subs/" + OBFUSCATED + ".srt": 10},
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

    def test_deobfuscate_job_named_like_the_file(self, tmp_path):
        for job in ("greatdistro", "greatdistro-2020"):
            directory = tmp_path / job
            filelist = make_files(directory, {"greatdistro.iso": 9000, "greatdistro.srt": 10})

            result = deobfuscate(make_mock_nzo(), filelist, job)

            assert files_in(directory) == {job + ".iso": 9000, job + ".srt": 10}, job
            assert sorted(result) == [str(directory / (job + ".iso")), str(directory / (job + ".srt"))], job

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
        assert decode_par2(parfile, set()) == [str(tmp_path / "par2test.bin")]

    def test_recover_par2_names(self, tmp_path):
        for case, existing, recovered in (
            ("free", {}, "random.bin"),
            ("taken", {"random.bin": 20}, "random.1.bin"),
        ):
            directory = tmp_path / case
            shutil.copytree(os.path.join(SAB_DATA_DIR, "deobfuscate_filenames"), directory)
            shutil.copy(directory / "rename.par2", directory / "rename.vol0+1.par2")
            filelist = [str(path) for path in directory.iterdir()]
            size = (directory / "E0CcYdGDFbeCAsT3LoID").stat().st_size
            make_files(directory, existing)

            result = recover_par2_names(filelist)

            expected = ["rename.par2", "rename.vol0+1.par2", recovered]
            assert sorted(result) == sorted(str(directory / name) for name in expected), case
            assert not (directory / "E0CcYdGDFbeCAsT3LoID").exists(), case
            assert (directory / recovered).stat().st_size == size, case
            for name in existing:
                assert (directory / name).stat().st_size == existing[name], case

    def test_recover_par2_names_returns_the_sanitized_name(self, tmp_path):
        directory = tmp_path / "job"
        shutil.copytree(os.path.join(SAB_DATA_DIR, "deobfuscate_filenames"), directory)
        rename_in_par2(directory / "rename.par2", b"random.bin", b" andom.bin")

        result = recover_par2_names([str(path) for path in directory.iterdir()])

        assert sorted(result) == [str(directory / "andom.bin"), str(directory / "rename.par2")]
        assert (directory / "andom.bin").exists()

    def test_get_biggest_file(self, tmp_path):
        small, big, small2, empty, empty2 = make_files(
            tmp_path, {"AAAA.bin": 10, "KKKK.bin": 100, "LLLL.bin": 10, "MMMM.bin": 0, "NNNN.bin": 0}
        )
        assert not get_biggest_file([])
        assert get_biggest_file([small]) == small
        assert not get_biggest_file([small, small2])
        assert get_biggest_file([small, small2, big]) == big
        assert get_biggest_file([empty, small]) == small
        assert not get_biggest_file([empty, empty2])

    def test_deobfuscate_subtitles(self, tmp_path):
        filelist = make_files(
            tmp_path, {"bigfile.avi": 9000, "bigfile.srt": 10, "dut.srt": 20, "ENG.SRT": 40, "readme.txt": 30}
        )
        renamed = {
            "bigfile.avi": 9000,
            "bigfile.srt": 10,
            "bigfile.dut.srt": 20,
            "bigfile.ENG.SRT": 40,
            "readme.txt": 30,
        }

        # The second time all names are already correct
        for _ in range(2):
            deobfuscate_subtitles(make_mock_nzo(), filelist)
            assert files_in(tmp_path) == renamed
            assert filelist == [str(tmp_path / name) for name in renamed]

    def test_deobfuscate_subtitles_without_video(self, tmp_path):
        files = {"Show.S01E01.srt": 9000, "Show.S01E02.srt": 10}
        filelist = make_files(tmp_path, files)
        deobfuscate_subtitles(make_mock_nzo(), filelist)
        assert files_in(tmp_path) == files
