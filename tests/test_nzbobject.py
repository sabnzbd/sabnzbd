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
tests.test_nzbobject - Testing functions in nzbobject.py
"""

import datetime
import hashlib
import os
import random
import zlib
import pytest
from array import array
from unittest import mock

import sabnzbd
from sabnzbd import decoder
from tests.testhelper import SAB_CACHE_DIR, create_and_read_nzb_fp

from sabnzbd.assembler import Assembler
from sabnzbd.nzb import NzbObject
from sabnzbd.nzb.article import Article
from sabnzbd.nzb.file import NzbFile
from sabnzbd.par2file import FilePar2Info, par2_block_matches
from sabnzbd.config import ConfigCat
from sabnzbd.constants import NORMAL_PRIORITY, MAX_BAD_ARTICLES
from sabnzbd.filesystem import globber, sanitize_filename, create_all_dirs, long_path


@pytest.mark.usefixtures("clean_cache_dir")
@pytest.mark.config({"download_dir": SAB_CACHE_DIR})
class TestNZO:
    def test_nzo_basic(self):
        # Need to create the Default category, as we would in normal instance
        # Otherwise it will try to save the config
        def_cat = ConfigCat("*", {"pp": 3, "script": "None", "priority": NORMAL_PRIORITY})

        # Create empty object, normally used to grab URL's
        nzo = NzbObject("test_basic")
        assert nzo.work_name == "test_basic"
        assert not nzo.files

        # Renaming a file twice should remove the redundant entry
        nzo.renamed_file("YENC NAME", "NZF NAME")
        assert nzo.renames["YENC NAME"] == "NZF NAME"
        nzo.renamed_file("PAR2 NAME", "YENC NAME")
        assert nzo.renames["PAR2 NAME"] == "NZF NAME"
        assert len(nzo.renames) == 1

        # Create NZB-file to import
        nzb_fp = create_and_read_nzb_fp("basic_rar5")

        # Very basic test of NZO creation with data
        nzo = NzbObject("test_basic_data", nzb_fp=nzb_fp)
        assert nzo.final_name == "test_basic_data"
        assert nzo.files
        assert nzo.files[0].filename == "testfile.rar"
        assert nzo.bytes == 283
        assert nzo.files[0].bytes == 283

        # work_name can be trimmed in Windows due to max-path-length
        assert "test_basic_data".startswith(nzo.work_name)
        assert os.path.exists(nzo.admin_path)

        # Check if there's an nzf file and the backed-up nzb
        assert globber(nzo.admin_path, "*.nzb.gz")
        assert globber(nzo.admin_path, "SABnzbd_nzf*")

        # Should have picked up the default category settings
        assert nzo.cat == "*"
        assert nzo.script == def_cat.script() == "None"
        assert nzo.priority == def_cat.priority() == NORMAL_PRIORITY
        assert nzo.repair and nzo.unpack and nzo.delete

        # TODO: More checks!

    def test_nzo_info_from_meta(self):
        """Only known meta fields end up in nzo_info, the internal ones cannot be set by an NZB"""
        ConfigCat("*", {"pp": 3, "script": "None", "priority": NORMAL_PRIORITY})
        metadata = {
            "propername": "Proper Name",
            "year": "2020",
            "missing_articles": "5",
            "bad_articles": "x",
            "download_time": "x",
            "RSS": "Fake feed",
        }
        nzb_fp = create_and_read_nzb_fp("basic_rar5", metadata=metadata)
        nzo = NzbObject("test_meta", nzb_fp=nzb_fp, nzo_info={"year": "1999"})

        # Already set values are kept
        assert nzo.nzo_info == {"propername": "Proper Name", "year": "1999"}
        nzo.increase_bad_articles_counter("missing_articles")
        assert nzo.nzo_info["missing_articles"] == 1

    def test_get_unique_filepath_subdirs(self):
        """Par2 can name a file inside a sub-directory of the job, which we have to create"""
        ConfigCat("*", {"pp": 3, "script": "None", "priority": NORMAL_PRIORITY})
        nzo = NzbObject("test_subdirs", nzb_fp=create_and_read_nzb_fp("basic_rar5"))

        filename, path = nzo.get_unique_filepath(sanitize_filename("sub/testfile.rar", allow_subdirs=True))
        assert filename == os.path.join("sub", "testfile.rar")
        assert path == os.path.join(nzo.download_path, "sub", "testfile.rar")
        # Created up front, so the assembler can write straight into it
        assert os.path.isdir(os.path.join(nzo.download_path, "sub"))

        # A repeat stays in the same folder, only the name is made unique
        filename, _path = nzo.get_unique_filepath(sanitize_filename("sub/testfile.rar", allow_subdirs=True))
        assert filename == os.path.join("sub", "testfile.1.rar")

    def test_check_existing_files_matches_subdirs(self):
        """On a retry the volumes can already be in the folder par2 named them in"""
        ConfigCat("*", {"pp": 3, "script": "None", "priority": NORMAL_PRIORITY})
        nzo = NzbObject("test_reuse", nzb_fp=create_and_read_nzb_fp("basic_rar5"))
        nzf = nzo.files[0]
        assert nzf.filename == "testfile.rar"

        # A previous run adopted the par2 name, which is recorded for exactly this purpose
        nzo.renamed_file("sub/testfile.rar", "testfile.rar")

        # Put it on disk where par2 named it, as that previous run would have left it
        subdir = os.path.join(nzo.download_path, "sub")
        create_all_dirs(subdir)
        existing_path = os.path.join(subdir, "testfile.rar")
        with open(existing_path, "wb") as existing_file:
            existing_file.write(b"already downloaded")

        nzo.check_existing_files(nzo.download_path)

        assert nzf.filename == os.path.join("sub", "testfile.rar"), "sub-directory was not matched, re-downloading"
        assert nzf.filepath == existing_path

    @pytest.mark.parametrize(
        "hostile_name",
        ["../escape.rar", "/escape.rar", "sub/../../escape.rar", "../../../../etc/escape.rar"],
    )
    def test_get_unique_filepath_cannot_escape_download_path(self, hostile_name):
        """Nothing a par2 can claim may put a file outside of the job folder"""
        ConfigCat("*", {"pp": 3, "script": "None", "priority": NORMAL_PRIORITY})
        nzo = NzbObject("test_no_escape", nzb_fp=create_and_read_nzb_fp("basic_rar5"))

        _filename, path = nzo.get_unique_filepath(sanitize_filename(hostile_name, allow_subdirs=True))

        resolved = os.path.normpath(path)
        assert resolved.startswith(os.path.normpath(nzo.download_path) + os.sep), "%s escaped to %s" % (
            hostile_name,
            resolved,
        )

    @pytest.mark.parametrize("hostile_name", ["http://../../../escape", "https://../escape", "a://../escape"])
    def test_url_nzbname_cannot_escape_download_dir(self, hostile_name):
        """A job name that looks like a URL is not exempt from sanitizing"""
        ConfigCat("*", {"pp": 3, "script": "None", "priority": NORMAL_PRIORITY})
        nzo = NzbObject("test_url_name", nzb_fp=create_and_read_nzb_fp("basic_rar5"), nzbname=hostile_name)

        assert os.sep not in nzo.work_name
        assert os.sep not in nzo.final_name
        assert os.path.dirname(os.path.normpath(nzo.download_path)) == os.path.normpath(long_path(SAB_CACHE_DIR))

    def test_purge_releases_par2_sessions(self):
        ConfigCat("*", {"pp": 3, "script": "None", "priority": NORMAL_PRIORITY})
        nzo = NzbObject("test_purge_sessions")
        session = mock.Mock()
        nzo.par2_sessions = {"test": session}
        with (
            mock.patch.object(sabnzbd, "ArticleCache", create=True),
            mock.patch.object(sabnzbd, "Assembler", create=True),
        ):
            nzo.purge_data()
        session.close.assert_called_once()
        assert nzo.par2_sessions == {}

    @pytest.mark.parametrize(
        "name, new_name, expected",
        [
            ("abc123.bin", "Real.Movie.2020.rar", 1000),
            ("abc123.bin", "Other.Movie.2020.rar", 1200),
            ("Real.Movie.2020.rar", "Other.Movie.2020.rar", None),
        ],
    )
    def test_rename_takes_par2_file_size(self, name, new_name, expected):
        nzo = NzbObject("test_par2_file_size")
        nzf = NzbFile(datetime.datetime(2026, 1, 1), name, [], 1000, nzo)
        nzf.filename = name
        nzf.file_size = 1200
        nzo.par2packs = {"set": {"Real.Movie.2020.rar": FilePar2Info("Real.Movie.2020.rar", b"\0" * 16, 1000)}}
        nzf.apply_par2_file_size()
        nzo.verify_nzf_filename(nzf, new_name)
        assert nzf.filename == new_name
        assert nzf.file_size == expected


class TestCheckAvailabilityRatio:
    """Tests for NzbObject.check_availability_ratio().

    Setup: 1000 bytes of main files + 100 bytes of par2 (10% ratio).
    Formula: availability_ratio = 100 * (bytes - bytes_missing) / (bytes - bytes_par2)
                                = 100 * (1100 - bytes_missing) / 1000
    Passes (>= req_completion_rate of 100.2) when bytes_missing <= 98.
    """

    BYTES_MAIN = 1000
    BYTES_PAR2 = 100
    BYTES_TOTAL = BYTES_MAIN + BYTES_PAR2  # 1100

    def _make_nzo(self, bytes_missing: int, bad_articles: int = MAX_BAD_ARTICLES + 1) -> NzbObject:
        """Create a bare NzbObject with counters set directly (no NZB file needed)."""
        nzo = NzbObject("test_availability")
        nzo.bytes = self.BYTES_TOTAL
        nzo.bytes_par2 = self.BYTES_PAR2
        nzo.bytes_missing = bytes_missing
        nzo.bad_articles = bad_articles
        return nzo

    def test_nothing_missing(self):
        """All files present: ratio is well above the threshold."""
        nzo = self._make_nzo(bytes_missing=0)
        result, ratio = nzo.check_availability_ratio()
        assert result is True
        assert ratio == pytest.approx(110.0)

    def test_par2_missing_main_complete(self):
        """Regression: missing par2 articles must not cause a job abort.

        Before the fix, a failing par2 article would both decrement bytes_par2
        and increment bytes_missing, collapsing the ratio even when all main
        files were intact:
            old state (all par2 lost): bytes_par2=0, bytes_missing=100
            old ratio = 100 * (1100-100) / (1100-0) ≈ 90.9%  →  ABORT (bug)

        After the fix, bytes_par2 is stable and bytes_missing only tracks
        non-par2 failures:
            new state: bytes_par2=100, bytes_missing=0
            new ratio = 100 * 1100 / 1000 = 110%  →  OK
        """
        # Confirm the old code path would have triggered an abort
        old_ratio = 100 * (self.BYTES_TOTAL - self.BYTES_PAR2) / (self.BYTES_TOTAL - 0)
        assert old_ratio < 100.2  # would have aborted the job

        # With the fix: par2 bytes are not counted in bytes_missing
        nzo = self._make_nzo(bytes_missing=0)  # bytes_par2 stays at 100
        result, ratio = nzo.check_availability_ratio()
        assert result is True
        assert ratio == pytest.approx(110.0)

    def test_main_missing_within_threshold(self):
        """Some main bytes missing but still within par2 repair capacity."""
        nzo = self._make_nzo(bytes_missing=50)  # 5% of main
        result, ratio = nzo.check_availability_ratio()
        assert result is True
        assert ratio == pytest.approx(105.0)

    def test_main_missing_beyond_threshold(self):
        """Main bytes missing beyond repair capacity: job cannot succeed."""
        nzo = self._make_nzo(bytes_missing=150)  # 15% of main
        result, ratio = nzo.check_availability_ratio()
        assert result is False
        assert ratio == pytest.approx(95.0)

    def test_few_bad_articles_bypass(self):
        """When bad_articles <= MAX_BAD_ARTICLES the check always passes,
        allowing RAR-only jobs with minor corruption to proceed."""
        # bytes_missing=500 would normally fail, but the guard kicks in first
        nzo = self._make_nzo(bytes_missing=500, bad_articles=MAX_BAD_ARTICLES)
        result, ratio = nzo.check_availability_ratio()
        assert result is True
        # req_ratio is returned unchanged when the guard triggers
        assert ratio == pytest.approx(100.2)

    def test_only_par2_nzb(self):
        """NZB that consists entirely of par2 files: guard prevents division
        by zero and the job is allowed to proceed."""
        nzo = NzbObject("test_availability_par2_only")
        nzo.bytes = self.BYTES_PAR2
        nzo.bytes_par2 = self.BYTES_PAR2  # bytes == bytes_par2
        nzo.bytes_missing = 0
        nzo.bad_articles = MAX_BAD_ARTICLES + 1
        result, _ratio = nzo.check_availability_ratio()
        assert result is True

    def test_no_par2_missing_data(self):
        """NZB with no par2 at all: missing main bytes directly fail the check."""
        nzo = NzbObject("test_availability_no_par2")
        nzo.bytes = self.BYTES_MAIN
        nzo.bytes_par2 = 0
        nzo.bytes_missing = 50  # 5% of total
        nzo.bad_articles = MAX_BAD_ARTICLES + 1
        result, ratio = nzo.check_availability_ratio()
        assert result is False
        assert ratio == pytest.approx(95.0)


@pytest.mark.usefixtures("clean_cache_dir")
@pytest.mark.config({"download_dir": SAB_CACHE_DIR})
class TestBlockAccounting:
    """Tests for the block accounting NzbObject does during the download.

    One set of two 10000-byte files at a 1000-byte block size, so 10 blocks each,
    downloaded in 2500-byte articles.
    """

    BLOCKSIZE = 1000
    BLOCKCOUNT = 10
    FILESIZE = 10000
    ARTICLE_SIZE = 2500

    def _make_nzf(self, nzo: NzbObject, name: str, failed_articles=()) -> NzbFile:
        nzf = NzbFile(datetime.datetime(2026, 1, 1), name, [], self.FILESIZE, nzo)
        nzf.filename = name
        for index, offset in enumerate(range(0, self.FILESIZE, self.ARTICLE_SIZE)):
            article = Article("<a%d-%s>" % (index, name), self.ARTICLE_SIZE, nzf)
            article.data_begin = offset
            article.data_size = self.ARTICLE_SIZE
            if index in failed_articles:
                article.failed = True
            else:
                article.crc32 = 1
                article.on_disk = True
                nzf.bytes_left -= self.ARTICLE_SIZE
            nzf.decodetable.append(article)
        return nzf

    def _make_parfile(self, nzo: NzbObject, name: str, blocks: int) -> NzbFile:
        nzf = NzbFile(datetime.datetime(2026, 1, 1), name, [], 100, nzo)
        nzf.filename = name
        nzf.set_par2("myset", 1, blocks)
        # An article left outstanding, so the file does not count as downloaded
        article = Article("<p-%s>" % name, 100, nzf)
        nzf.articles[article] = article
        nzf.decodetable.append(article)
        return nzf

    def _make_nzo(self, failed_articles=()) -> NzbObject:
        nzo = NzbObject("test_block_accounting")
        nzo.par2packs["myset"] = {
            name: FilePar2Info(name, b"\0" * 16, self.FILESIZE, None, False, self.BLOCKSIZE, self.BLOCKCOUNT)
            for name in ("file1.rar", "file2.rar")
        }
        nzo.finished_files = [
            self._make_nzf(nzo, "file1.rar", failed_articles),
            self._make_nzf(nzo, "file2.rar"),
        ]
        nzo.extrapars["myset"] = [
            self._make_parfile(nzo, "myset.vol00+01.par2", 1),
            self._make_parfile(nzo, "myset.vol01+02.par2", 2),
            self._make_parfile(nzo, "myset.vol03+04.par2", 4),
        ]
        return nzo

    def test_undamaged(self):
        nzo = self._make_nzo()
        assert nzo.blocks_destroyed("myset") == 0

    def test_block_size_of_a_described_file(self):
        nzo = self._make_nzo()
        assert nzo.par2_block_size("file1.rar") == self.BLOCKSIZE

    def test_a_file_no_set_names_takes_the_block_size_every_set_shares(self):
        """An obfuscated file before it is renamed"""
        nzo = self._make_nzo()
        assert nzo.par2_block_size("abc123.bin") == self.BLOCKSIZE

    def test_no_block_size_where_the_sets_disagree(self):
        nzo = self._make_nzo()
        nzo.par2packs["other"] = {
            "other.rar": FilePar2Info("other.rar", b"\0" * 16, self.FILESIZE, None, False, self.BLOCKSIZE * 2, 1)
        }
        assert nzo.par2_block_size("abc123.bin") == 0
        assert nzo.par2_block_size("other.rar") == self.BLOCKSIZE * 2

    def test_no_block_size_before_a_set_is_parsed(self):
        nzo = self._make_nzo()
        nzo.par2packs.clear()
        assert nzo.par2_block_size("file1.rar") == 0

    def test_one_lost_article_destroys_every_block_it_touches(self):
        """A 2500-byte article covers part of blocks 2, 3 and 4."""
        nzo = self._make_nzo(failed_articles=(1,))
        assert nzo.blocks_destroyed("myset") == 3

    def test_unknown_set(self):
        nzo = self._make_nzo()
        assert nzo.blocks_destroyed("other") is None

    def test_no_block_geometry(self):
        """Jobs queued before the geometry was recorded fall back to the heuristic."""
        nzo = self._make_nzo(failed_articles=(1,))
        nzo.par2packs["myset"]["file2.rar"].blocksize = 0
        assert nzo.blocks_destroyed("myset") is None

    def test_file_assembled_at_a_different_layout(self):
        nzo = self._make_nzo(failed_articles=(1,))
        nzo.finished_files[1].direct_written = False
        assert nzo.blocks_destroyed("myset") is None

    def test_articles_reloaded_on_a_retry_leave_no_count(self):
        """Their offsets are not known, so the blocks they hold cannot be placed"""
        nzo = self._make_nzo(failed_articles=(1,))
        reloaded = nzo.finished_files[0].decodetable[2]
        reloaded.crc32 = reloaded.data_begin = reloaded.data_size = None
        assert nzo.blocks_destroyed("myset") is None

    def test_only_finished_files_count(self):
        """The count is a lower bound that grows as files complete."""
        nzo = self._make_nzo(failed_articles=(1,))
        nzo.finished_files = nzo.finished_files[:1]
        assert nzo.blocks_destroyed("myset") == 3

    def test_decoded_articles_not_yet_written_are_not_destroyed(self):
        """An article held in the article cache is on its way to the disk"""
        nzo = self._make_nzo(failed_articles=(1,))
        for article in nzo.finished_files[0].decodetable:
            if article.on_disk:
                article.on_disk = False
                article.decoded = True
        assert nzo.blocks_destroyed("myset") == 3

    def test_another_sets_recovery_blocks_do_not_count(self):
        nzo = self._make_nzo(failed_articles=(1,))
        nzo.extrapars["otherset"] = nzo.extrapars.pop("myset")
        for nzf in nzo.extrapars["otherset"]:
            nzf.setname = "otherset"
        assert nzo.blocks_beyond_recovery() is True

    def test_within_recovery(self):
        nzo = self._make_nzo(failed_articles=(1,))
        assert nzo.blocks_beyond_recovery() is False

    def test_beyond_recovery(self):
        nzo = self._make_nzo(failed_articles=(1,))
        nzo.extrapars["myset"] = nzo.extrapars["myset"][:1]
        assert nzo.blocks_beyond_recovery() is True

    def test_beyond_recovery_needs_geometry(self):
        """Without geometry there is no fact to state, whatever the damage."""
        nzo = self._make_nzo(failed_articles=(0, 1, 2, 3))
        nzo.par2packs.clear()
        assert nzo.blocks_beyond_recovery() is False

    def _make_volumes(self, nzo: NzbObject, sizes: dict[str, int]) -> list[NzbFile]:
        nzo.repair = True
        nzo.extrapars.clear()
        nzo.files = []
        for name, size in sizes.items():
            nzf = NzbFile(datetime.datetime(2026, 1, 1), name, [], size, nzo)
            nzf.filename = name
            nzo.files.append(nzf)
        return nzo.files[:]

    def test_postpone_pars_estimates_single_number_volumes_by_size(self):
        nzo = self._make_nzo()
        index, small, large, data = self._make_volumes(
            nzo,
            {
                "myset.vol-01.par2": 500,
                "myset.vol-02.par2": 3 * (self.BLOCKSIZE + 68) + 100,
                "myset.vol-010.par2": 20 * (self.BLOCKSIZE + 68) + 100,
                "myset.rar": self.FILESIZE,
            },
        )
        nzo.postpone_pars("myset")
        assert set(nzo.files) == {index, data}
        assert nzo.extrapars["myset"] == [small, large]
        assert (small.vol, small.blocks) == (2, 3)
        assert (large.vol, large.blocks) == (10, 20)

    def test_postpone_pars_leaves_single_number_volumes_without_a_block_size(self):
        nzo = self._make_nzo()
        volumes = self._make_volumes(nzo, {"myset.vol-01.par2": 500, "myset.vol-02.par2": 5000})
        nzo.par2packs.clear()
        nzo.postpone_pars("myset")
        assert set(nzo.files) == set(volumes)
        assert nzo.extrapars["myset"] == []

    def test_single_number_volumes_count_towards_recovery(self):
        nzo = self._make_nzo(failed_articles=(0, 1, 2, 3))
        self._make_volumes(
            nzo,
            {
                "myset.vol-02.par2": 3 * (self.BLOCKSIZE + 68) + 100,
                "myset.vol-04.par2": 20 * (self.BLOCKSIZE + 68) + 100,
            },
        )
        nzo.postpone_pars("myset")
        assert nzo.blocks_destroyed("myset") == self.BLOCKCOUNT
        assert nzo.blocks_beyond_recovery() is False

    def test_prospective_add_sizes_against_the_blocks_destroyed(self):
        nzo = self._make_nzo(failed_articles=(1,))
        nzo.prospective_add(nzo.finished_files[0])
        assert sorted(nzf.blocks for nzf in nzo.files) == [1, 2]

    def test_prospective_add_tops_up_rather_than_stacks(self):
        nzo = self._make_nzo(failed_articles=(1,))
        nzo.prospective_add(nzo.finished_files[0])
        nzo.prospective_add(nzo.finished_files[0])
        assert sorted(nzf.blocks for nzf in nzo.files) == [1, 2]

    def _added_for_downloading(self, failed_articles, change=None) -> int:
        """Blocks prospective_add asks for when file1.rar is still downloading"""
        nzo = self._make_nzo()
        nzo.extrapars["myset"] = [self._make_parfile(nzo, "myset.vol%02d+01.par2" % i, 1) for i in range(12)]
        downloading = self._make_nzf(nzo, "file1.rar", failed_articles)
        if change:
            change(downloading)
        nzo.finished_files.remove(nzo.finished_files[0])
        nzo.files.append(downloading)
        nzo.prospective_add(downloading)
        return len([nzf for nzf in nzo.files if nzf.is_par2])

    @pytest.mark.parametrize(
        "failed_articles, blocks",
        [
            # Each 2500-byte article lies across 3 of the 1000-byte blocks
            ((0, 2), 6),
            # Neighbours share the block at their boundary
            ((1, 2), 6),
            ((0, 1, 2, 3), 10),
        ],
    )
    def test_prospective_add_places_failures_of_a_file_still_downloading(self, failed_articles, blocks):
        assert self._added_for_downloading(failed_articles) == blocks

    def test_an_article_out_of_place_falls_back_to_sizing_runs_from_their_bytes(self):
        """Each run can then touch one block more than its bytes fill"""

        def shift(nzf):
            nzf.decodetable[3].data_begin += 100

        assert self._added_for_downloading((0, 2), shift) == 8

    def test_a_segment_missing_from_the_nzb_falls_back_to_sizing_runs_from_their_bytes(self):
        def drop_last(nzf):
            nzf.decodetable.pop()

        assert self._added_for_downloading((0, 2), drop_last) == 8

    def test_failures_of_a_file_still_downloading_do_not_make_it_hopeless(self):
        """Only the exact count of a finished file can say the set is beyond recovery"""
        nzo = self._make_nzo()
        downloading = self._make_nzf(nzo, "file1.rar", failed_articles=(0, 1, 2, 3))
        nzo.finished_files.remove(nzo.finished_files[0])
        nzo.files.append(downloading)
        nzo.extrapars["myset"] = nzo.extrapars["myset"][:1]
        assert nzo.blocks_beyond_recovery() is False

    def test_a_failed_article_adds_par2_before_its_file_finishes(self):
        nzo = self._make_nzo()
        downloading = self._make_nzf(nzo, "file1.rar")
        nzo.finished_files.remove(nzo.finished_files[0])
        nzo.files.append(downloading)
        downloading.import_finished = True
        failed, outstanding = downloading.decodetable[:2]
        downloading.articles = {failed: failed, outstanding: outstanding}
        with mock.patch.object(nzo, "prospective_add") as prospective_add:
            nzo.remove_article(failed, False)
        prospective_add.assert_called_once_with(downloading)

    def test_failed_articles_add_par2_at_most_once_per_interval(self):
        nzo = self._make_nzo()
        downloading = self._make_nzf(nzo, "file1.rar")
        nzo.finished_files.remove(nzo.finished_files[0])
        nzo.files.append(downloading)
        downloading.import_finished = True
        downloading.articles = {article: article for article in downloading.decodetable}
        first, second, third, _ = downloading.decodetable
        with (
            mock.patch.object(nzo, "prospective_add") as prospective_add,
            mock.patch("sabnzbd.nzb.object.time.monotonic", side_effect=[100.0, 100.5, 101.0]),
        ):
            nzo.remove_article(first, False)
            nzo.remove_article(second, False)
            assert prospective_add.call_count == 1
            nzo.remove_article(third, False)
            assert prospective_add.call_count == 2

    def test_a_file_that_finishes_adds_par2_whatever_the_interval(self):
        nzo = self._make_nzo()
        downloading = self._make_nzf(nzo, "file1.rar")
        nzo.finished_files.remove(nzo.finished_files[0])
        nzo.files.append(downloading)
        downloading.import_finished = True
        last = downloading.decodetable[-1]
        downloading.articles = {last: last}
        downloading.bytes_left = last.bytes
        nzo.next_prospective_add = float("inf")
        with mock.patch.object(nzo, "prospective_add") as prospective_add:
            nzo.remove_article(last, False)
        prospective_add.assert_called_once_with(downloading)

    def test_damage_no_set_describes(self):
        """A file the packs do not name is damage the accounting cannot locate."""
        nzo = self._make_nzo()
        obfuscated = self._make_nzf(nzo, "abc123def.bin", failed_articles=(0, 1, 2, 3))
        nzo.finished_files.append(obfuscated)
        # It counts against no set, so the exact number cannot see it
        assert nzo.blocks_destroyed("myset") == 0

    def test_prospective_add_covers_damage_no_set_describes(self):
        """Regression: an unnamed file reads as undamaged and must not fetch nothing."""
        nzo = self._make_nzo()
        obfuscated = self._make_nzf(nzo, "abc123def.bin", failed_articles=(0, 1, 2, 3))
        nzo.finished_files.append(obfuscated)
        nzo.bad_articles = 4

        nzo.prospective_add(obfuscated)
        assert sorted(nzf.blocks for nzf in nzo.files) == [1, 2, 4]

    def test_undamaged_file_the_packs_do_not_name(self):
        """Only a file that lost articles leaves damage unaccounted for."""
        nzo = self._make_nzo()
        nzo.finished_files.append(self._make_nzf(nzo, "abc123def.bin"))
        nzo.bad_articles = 4

        nzo.prospective_add(nzo.finished_files[0])
        assert [nzf.blocks for nzf in nzo.files] == []

    def test_prospective_add_falls_back_to_bad_articles(self):
        nzo = self._make_nzo(failed_articles=(1,))
        nzo.par2packs.clear()
        nzo.bad_articles = 5
        nzo.prospective_add(nzo.finished_files[0])
        assert sorted(nzf.blocks for nzf in nzo.files) == [1, 2, 4]


@pytest.mark.usefixtures("clean_cache_dir")
@pytest.mark.config({"download_dir": SAB_CACHE_DIR})
class TestRenameOnDisk:
    """A file already on disk is renamed when its name is checked during the download"""

    @pytest.fixture
    def nzo(self):
        ConfigCat("*", {"pp": 3, "script": "None", "priority": NORMAL_PRIORITY})
        try:
            sabnzbd.Assembler = Assembler()
            yield NzbObject("test_rename_on_disk", nzb_fp=create_and_read_nzb_fp("obfuscated_single_rar_set"))
        finally:
            sabnzbd.Assembler.close_all_writers()
            del sabnzbd.Assembler

    @staticmethod
    def start_writing(nzf: NzbFile, md5of16k: bytes) -> str:
        """Create the file under its NZB name, as happens before par2 data is known"""
        nzf.md5of16k = md5of16k
        path = nzf.prepare_filepath()
        with open(path, "wb") as fp:
            fp.write(md5of16k)
        return path

    @staticmethod
    def read(path: str) -> bytes:
        with open(path, "rb") as fp:
            return fp.read()

    def test_par2_after_writing_started_renames(self, nzo):
        nzf = nzo.files[0]
        old_path = self.start_writing(nzf, b"a" * 16)
        assert not nzf.filename_checked

        nzo.md5of16k = {b"a" * 16: "real.rar"}
        nzo.verify_all_filenames_and_resort()

        assert nzf.filename == "real.rar"
        assert nzf.filepath == os.path.join(nzo.download_path, "real.rar")
        assert self.read(nzf.filepath) == b"a" * 16
        assert not os.path.exists(old_path)

    def test_swapped_nzb_names_end_up_correct(self, nzo):
        one, two = nzo.files[:2]
        one_name, two_name = one.filename, two.filename
        self.start_writing(one, b"1" * 16)
        self.start_writing(two, b"2" * 16)

        nzo.md5of16k = {b"1" * 16: two_name, b"2" * 16: one_name}
        nzo.verify_all_filenames_and_resort()

        assert (one.filename, two.filename) == (two_name, one_name)
        assert self.read(os.path.join(nzo.download_path, two_name)) == b"1" * 16
        assert self.read(os.path.join(nzo.download_path, one_name)) == b"2" * 16
        assert self.read(one.filepath) == b"1" * 16
        assert self.read(two.filepath) == b"2" * 16

    def test_checked_name_is_kept_and_newcomer_gets_unique_name(self, nzo):
        checked, newcomer = nzo.files[:2]
        self.start_writing(checked, b"1" * 16)
        self.start_writing(newcomer, b"2" * 16)
        nzo.md5of16k = {b"1" * 16: "real.rar"}
        nzo.verify_nzf_filename(checked)
        assert checked.filename_checked

        nzo.md5of16k[b"2" * 16] = "real.rar"
        nzo.verify_nzf_filename(newcomer)

        assert checked.filename == "real.rar"
        assert self.read(checked.filepath) == b"1" * 16
        assert newcomer.filename == "real.1.rar"
        assert self.read(newcomer.filepath) == b"2" * 16

    def test_checked_name_that_sanitizes_to_itself_is_kept(self, nzo):
        nzf = nzo.files[0]
        self.start_writing(nzf, b"a" * 16)
        nzo.md5of16k = {b"a" * 16: "real.rar"}
        nzo.verify_nzf_filename(nzf)
        assert nzf.filename_checked

        nzo.rename_nzf(nzf, "./real.rar")

        assert nzf.filename == "real.rar"
        assert self.read(nzf.filepath) == b"a" * 16

    def test_file_moved_aside_drops_the_par2_size_of_its_old_name(self, nzo):
        holder, nzf = nzo.files[:2]
        nzo.par2packs = {"set": {"real.rar": FilePar2Info("real.rar", b"\0" * 16, 1000)}}
        holder.filename = "real.rar"
        holder.apply_par2_file_size()
        assert holder.file_size == 1000
        self.start_writing(holder, b"1" * 16)
        self.start_writing(nzf, b"2" * 16)

        nzo.md5of16k = {b"2" * 16: "real.rar"}
        nzo.verify_nzf_filename(nzf)

        assert nzf.filename == "real.rar"
        assert holder.filename == "real.1.rar"
        assert not holder.file_size

    def test_failed_rename_keeps_old_name(self, nzo):
        nzf = nzo.files[0]
        old_name = nzf.filename
        old_path = self.start_writing(nzf, b"a" * 16)

        nzo.md5of16k = {b"a" * 16: "real.rar"}
        with mock.patch("os.replace", side_effect=PermissionError("in use")):
            nzo.verify_all_filenames_and_resort()

        assert nzf.filename == old_name
        assert nzf.filepath == old_path
        assert self.read(old_path) == b"a" * 16
        assert "real.rar" not in nzo.renames
        assert "real.rar" not in nzo.filenames
        assert not nzf.filename_checked

        nzo.verify_all_filenames_and_resort()
        assert nzf.filename == "real.rar"
        assert self.read(nzf.filepath) == b"a" * 16

    def test_open_file_renamed_into_par2_subdirectory(self, nzo):
        nzf = nzo.files[0]
        self.start_writing(nzf, b"a" * 16)
        writer = sabnzbd.Assembler.get_writer(nzf, stream=True)

        nzo.md5of16k = {b"a" * 16: "sub/real.rar"}
        nzo.verify_all_filenames_and_resort()

        writer.write(b"b" * 16, 16)
        sabnzbd.Assembler.flush_writer(nzf)
        assert nzf.filepath == os.path.join(nzo.download_path, "sub", "real.rar")
        assert self.read(nzf.filepath) == b"a" * 16 + b"b" * 16

    def test_yenc_name_held_by_another_file_does_not_rename_repeatedly(self, nzo):
        holder, nzf = nzo.files[:2]
        holder.filename = holder_name = "Some.Movie.2020.part01.rar"
        self.start_writing(holder, b"1" * 16)
        old_path = self.start_writing(nzf, b"2" * 16)

        for _ in range(3):
            nzo.verify_nzf_filename(nzf, holder_name)

        assert nzf.filepath == old_path
        assert self.read(old_path) == b"2" * 16

    def test_yenc_name_renames_file_on_disk_once(self, nzo):
        nzf = nzo.files[0]
        self.start_writing(nzf, b"a" * 16)

        for _ in range(3):
            nzo.verify_nzf_filename(nzf, "Some.Movie.2020.part01.rar")

        assert nzf.filename == "Some.Movie.2020.part01.rar"
        assert self.read(os.path.join(nzo.download_path, "Some.Movie.2020.part01.rar")) == b"a" * 16

    @staticmethod
    def decode_first_article(nzf: NzbFile, data: bytes, yenc_name: str):
        response = mock.Mock(
            sink_failed=False,
            data=bytearray(data),
            part_begin=0,
            part_size=len(data),
            bytes_decoded=len(data),
            end_size=len(data),
            block_size=0,
            block_crcs=None,
            file_name=yenc_name,
            crc=0,
            file_size=len(data),
            md5of16k=None,
        )
        decoder.decode_yenc(nzf.decodetable[0], response)

    @staticmethod
    def create(path: str):
        with open(path, "wb") as fp:
            fp.write(b"a")

    def test_first_article_renames_to_checked_name(self, nzo):
        nzf = nzo.files[0]
        old_path = nzf.prepare_filepath()
        self.create(old_path)
        nzo.md5of16k = {hashlib.md5(b"data").digest(): "real.rar"}

        self.decode_first_article(nzf, b"data", "obfuscated.rar")

        assert nzf.filename_checked
        assert nzf.filepath == os.path.join(nzo.download_path, "real.rar")
        assert os.path.exists(nzf.filepath)
        assert not os.path.exists(old_path)

    def test_right_nzb_name_is_not_touched(self, nzo):
        nzf = nzo.files[0]
        path = nzf.prepare_filepath()
        self.create(path)
        nzo.md5of16k = {hashlib.md5(b"data").digest(): nzf.filename}

        with mock.patch("os.replace") as replace:
            self.decode_first_article(nzf, b"data", nzf.filename)

        replace.assert_not_called()
        assert nzf.filename_checked
        assert nzf.filepath == path

    BLOCKSIZE = 1000

    @classmethod
    def par2info(cls, name: str, data: bytes) -> FilePar2Info:
        crcs = [
            zlib.crc32(data[start : start + cls.BLOCKSIZE].ljust(cls.BLOCKSIZE, b"\0"))
            for start in range(0, len(data), cls.BLOCKSIZE)
        ]
        return FilePar2Info(
            name, b"", len(data), blocksize=cls.BLOCKSIZE, blockcount=len(crcs), blockcrcs=array("I", crcs)
        )

    @classmethod
    def receive_without_first_article(cls, nzo: NzbObject, nzf: NzbFile, data: bytes, size: int = 700):
        """Decode every article of the file intact but the first, which fails on every server"""
        first, *articles = cls.add_articles(nzf, len(data), size)
        for article in articles:
            cls.receive(nzo, article, data, size)
        nzo.remove_article(first, success=False)

    @staticmethod
    def add_articles(nzf: NzbFile, length: int, size: int = 700) -> list[Article]:
        """Make the file length bytes long in articles of size bytes"""
        first = nzf.decodetable[0]
        nzf.decodetable = [first]
        nzf.articles = {first: first}
        for index in range(1, -(-length // size)):
            nzf.add_article(("extra%d@test" % index, size))
        nzf.import_finished = True
        nzf.type = "yenc"
        return nzf.decodetable

    @classmethod
    def receive(cls, nzo: NzbObject, article: Article, data: bytes, size: int = 700, split: bool = True):
        """Decode the article intact, split at the block size or not split when the block size was not known yet"""
        begin = article.nzf.decodetable.index(article) * size
        end = min(begin + size, len(data))
        crcs = []
        position = begin
        while position < end:
            piece_end = min((position // cls.BLOCKSIZE + 1) * cls.BLOCKSIZE, end)
            crcs.append(zlib.crc32(data[position:piece_end]))
            position = piece_end
        article.data_begin = begin
        article.data_size = article.decoded_size = end - begin
        article.crc32 = zlib.crc32(data[begin:end])
        article.block_size = cls.BLOCKSIZE if split else 0
        article.block_crcs = array("I", crcs) if split else None
        nzo.remove_article(article, success=True)

    def test_failed_first_article_names_file_from_par2_blocks(self, nzo):
        nzf = nzo.files[0]
        old_path = nzf.prepare_filepath()
        self.create(old_path)
        data = random.Random(1).randbytes(4500)
        nzo.par2packs = {
            "set": {
                "real.rar": self.par2info("real.rar", data),
                "other.rar": self.par2info("other.rar", random.Random(2).randbytes(4500)),
            }
        }

        self.receive_without_first_article(nzo, nzf, data)

        assert nzf.filename_checked
        assert nzf.filename == "real.rar"
        assert nzf.filepath == os.path.join(nzo.download_path, "real.rar")
        assert os.path.exists(nzf.filepath)
        assert not os.path.exists(old_path)
        assert nzf.file_size == 4500

    def test_file_without_path_is_named_from_par2_blocks(self, nzo):
        nzf = nzo.files[0]
        data = random.Random(1).randbytes(4500)
        nzo.par2packs = {"set": {"real.rar": self.par2info("real.rar", data)}}

        self.receive_without_first_article(nzo, nzf, data)

        assert nzf.filename == "real.rar"
        assert nzf.filepath is None

    def test_identical_files_are_not_named_from_par2_blocks(self, nzo):
        nzf = nzo.files[0]
        old_name = nzf.filename
        data = random.Random(1).randbytes(4500)
        nzo.par2packs = {"set": {"one.rar": self.par2info("one.rar", data), "two.rar": self.par2info("two.rar", data)}}

        self.receive_without_first_article(nzo, nzf, data)

        assert nzf.filename == old_name
        assert not nzf.filename_checked

    def test_file_outside_par2_is_not_named_from_par2_blocks(self, nzo):
        nzf = nzo.files[0]
        old_name = nzf.filename
        nzo.par2packs = {"set": {"real.rar": self.par2info("real.rar", b"a" * 1000 + bytes(2000) + b"a" * 1500)}}

        # Only blocks 1 and 2 are covered, both zeros
        self.receive_without_first_article(nzo, nzf, bytes(3000))

        assert nzf.filename == old_name
        assert not nzf.filename_checked

    def test_file_with_md5of16k_is_not_named_from_par2_blocks(self, nzo):
        nzf = nzo.files[0]
        old_name = nzf.filename
        nzf.md5of16k = b"a" * 16
        data = random.Random(1).randbytes(4500)
        nzo.par2packs = {"set": {"real.rar": self.par2info("real.rar", data)}}

        self.receive_without_first_article(nzo, nzf, data)

        assert nzf.filename == old_name
        assert not nzf.filename_checked

    def test_par2_block_name_held_by_checked_file_is_not_taken(self, nzo):
        holder, nzf = nzo.files[:2]
        holder.filename = "real.rar"
        holder.filename_checked = True
        old_name = nzf.filename
        data = random.Random(1).randbytes(4500)
        nzo.par2packs = {"set": {"real.rar": self.par2info("real.rar", data)}}

        self.receive_without_first_article(nzo, nzf, data)

        assert nzf.filename == old_name

    def test_failed_rename_from_par2_blocks_keeps_old_name(self, nzo):
        nzf = nzo.files[0]
        old_name = nzf.filename
        old_path = nzf.prepare_filepath()
        self.create(old_path)
        data = random.Random(1).randbytes(4500)
        nzo.par2packs = {"set": {"real.rar": self.par2info("real.rar", data)}}

        with mock.patch("os.replace", side_effect=PermissionError("in use")):
            self.receive_without_first_article(nzo, nzf, data)

        assert nzf.filename == old_name
        assert nzf.filepath == old_path
        assert os.path.exists(old_path)
        assert not nzf.filename_checked

        nzo.match_par2_blocks(nzf)
        assert nzf.filename == "real.rar"
        assert nzf.filename_checked

    def test_later_article_names_file_from_par2_blocks(self, nzo):
        nzf = nzo.files[0]
        data = random.Random(1).randbytes(4500)
        nzo.par2packs = {"set": {"real.rar": self.par2info("real.rar", data)}}
        first, *articles = self.add_articles(nzf, len(data))

        nzo.remove_article(first, success=False)
        assert not nzf.filename_checked
        # Articles 1 to 4 cover blocks 1 and 2
        for article in articles[:4]:
            self.receive(nzo, article, data)

        assert nzf in nzo.files
        assert nzf.filename == "real.rar"
        assert nzf.filename_checked

    def test_articles_decoded_before_par2_count_when_it_arrives(self, nzo):
        nzf = nzo.files[0]
        data = random.Random(1).randbytes(4500)
        first, *articles = self.add_articles(nzf, len(data), size=500)
        nzo.remove_article(first, success=False)
        for article in articles[:-1]:
            self.receive(nzo, article, data, size=500, split=False)
        assert not nzf.filename_checked

        nzo.par2packs = {"set": {"real.rar": self.par2info("real.rar", data)}}
        nzo.verify_all_filenames_and_resort()

        assert nzf.filename == "real.rar"
        assert nzf.filename_checked

    def test_swapped_nzb_names_with_missing_first_articles_end_up_correct(self, nzo):
        one, two = nzo.files[:2]
        one_name, two_name = one.filename, two.filename
        one_data = random.Random(1).randbytes(4500)
        two_data = random.Random(2).randbytes(4500)
        for nzf in (one, two):
            self.create(nzf.prepare_filepath())
        nzo.par2packs = {
            "set": {two_name: self.par2info(two_name, one_data), one_name: self.par2info(one_name, two_data)}
        }

        for nzf, data in ((one, one_data), (two, two_data)):
            first, *articles = self.add_articles(nzf, len(data))
            nzo.remove_article(first, success=False)
            for article in articles[:4]:
                self.receive(nzo, article, data)

        assert (one.filename, two.filename) == (two_name, one_name)
        assert one.filepath == os.path.join(nzo.download_path, two_name)
        assert two.filepath == os.path.join(nzo.download_path, one_name)
        assert os.path.exists(one.filepath)
        assert os.path.exists(two.filepath)

    def test_no_par2_block_matching_while_first_article_is_slow(self, nzo):
        nzf = nzo.files[0]
        data = random.Random(1).randbytes(4500)
        nzo.par2packs = {"set": {"real.rar": self.par2info("real.rar", data)}}
        articles = self.add_articles(nzf, len(data))[1:]

        with mock.patch("sabnzbd.nzb.object.match_par2_blocks") as match:
            for article in articles:
                self.receive(nzo, article, data)
            nzo.verify_all_filenames_and_resort()

        match.assert_not_called()
        assert not nzf.filename_checked

    def test_first_article_found_after_par2_block_match_changes_nothing(self, nzo):
        nzf = nzo.files[0]
        data = random.Random(1).randbytes(4500)
        nzo.par2packs = {"set": {"real.rar": self.par2info("real.rar", data)}}
        nzo.md5of16k = {hashlib.md5(data[:700]).digest(): "other.rar"}
        first, *articles = self.add_articles(nzf, len(data))
        nzo.remove_article(first, success=False)
        for article in articles[:4]:
            self.receive(nzo, article, data)

        self.decode_first_article(nzf, data[:700], "obfuscated.rar")

        assert nzf.filename == "real.rar"

    def test_later_articles_check_only_the_articles_around_them(self, nzo):
        nzf = nzo.files[0]
        data = random.Random(1).randbytes(50000)
        nzo.par2packs = {"set": {"real.rar": self.par2info("real.rar", random.Random(2).randbytes(50000))}}
        first, *articles = self.add_articles(nzf, len(data))
        nzo.remove_article(first, success=False)

        with (
            mock.patch("sabnzbd.nzb.object.par2_block_matches", wraps=par2_block_matches) as nearby,
            mock.patch("sabnzbd.nzb.object.match_par2_blocks") as match,
        ):
            for article in articles:
                self.receive(nzo, article, data)

        assert nearby.call_count == len(articles)
        assert max(len(call.args[0]) for call in nearby.call_args_list) <= 7
        match.assert_not_called()
