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
import os
import pytest
from unittest import mock

import sabnzbd
from tests.testhelper import SAB_CACHE_DIR, create_and_read_nzb_fp

from sabnzbd.directunpacker import DirectUnpacker
from sabnzbd.nzb import NzbObject
from sabnzbd.nzb.article import Article
from sabnzbd.nzb.file import NzbFile
from sabnzbd.par2file import FilePar2Info
from sabnzbd.constants import NORMAL_PRIORITY, MAX_BAD_ARTICLES
from sabnzbd.filesystem import globber, sanitize_filename, create_all_dirs, long_path


@pytest.mark.usefixtures("clean_cache_dir")
@pytest.mark.config({"download_dir": SAB_CACHE_DIR})
class TestNZO:
    def test_last_rar_after_first_rar(self):
        """To find unwanted extensions early"""
        sabnzbd.cfg.unwanted_extensions.set("exe")
        rars = ["a.part1.rar", "a.part2.rar", "a.part3.rar"]
        for others in ([], ["a.par2"]):
            nzo = NzbObject("test_sort")
            nzo.files = [NzbFile(nzo.avg_date, name, [(name, 10)], 10, nzo) for name in rars + others]
            nzo.sort_nzfs()
            assert [nzf.filename for nzf in nzo.files] == [*others, rars[0], rars[2], rars[1]]

    def test_nzo_basic(self):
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
        assert nzo.script == "None"
        assert nzo.priority == NORMAL_PRIORITY
        assert nzo.repair and nzo.unpack and nzo.delete

    def test_nzo_info_from_meta(self):
        """Only known meta fields end up in nzo_info, the internal ones cannot be set by an NZB"""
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
        # Otherwise repair can prefer a partly downloaded par2 file over a complete one
        assert nzf.completed

    def test_on_disk_includes_files_still_downloading(self):
        """An aborted job has incomplete files that a Retry should not take for complete ones"""
        nzo = NzbObject("test_on_disk")
        names = ["finished.bin", "complete.bin", "downloading.bin", "set.vol0+1.par2"]
        finished, complete, downloading, postponed = nzfs = [
            NzbFile(nzo.avg_date, name, [(name, 10), (name + "2", 10)], 20, nzo) for name in names
        ]
        for nzf in nzfs:
            nzf.finish_import()
            nzf.decodetable[0].on_disk = True
        complete.decodetable[1].on_disk = True
        nzo.finished_files = [finished, complete]
        nzo.files = [downloading]
        # A volume is postponed when its first article arrived before the par2 file that describes the set
        nzo.extrapars = {"set": [postponed]}
        assert nzo.on_disk() == {
            "finished.bin": [True, False],
            "downloading.bin": [True, False],
            "set.vol0+1.par2": [True, False],
        }

    @pytest.mark.parametrize(
        "hostile_name",
        ["../escape.rar", "/escape.rar", "sub/../../escape.rar", "../../../../etc/escape.rar"],
    )
    def test_get_unique_filepath_cannot_escape_download_path(self, hostile_name):
        """Nothing a par2 can claim may put a file outside of the job folder"""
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
        nzo = NzbObject("test_url_name", nzb_fp=create_and_read_nzb_fp("basic_rar5"), nzbname=hostile_name)

        assert os.sep not in nzo.work_name
        assert os.sep not in nzo.final_name
        assert os.path.dirname(os.path.normpath(nzo.download_path)) == os.path.normpath(long_path(SAB_CACHE_DIR))

    def test_purge_releases_par2_sessions(self):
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


def test_check_availability_ratio():
    """What is left of a job has to be at least 100.2% of its size without par2"""
    nzo = NzbObject("test_availability")
    many, few = MAX_BAD_ARTICLES + 1, MAX_BAD_ARTICLES
    for size, par2, missing, bad_articles, expected in (
        (1100, 100, 0, many, (True, 110.0)),
        (1100, 100, 50, many, (True, 105.0)),
        (1100, 100, 98, many, (True, 100.2)),
        (1100, 100, 99, many, (False, 100.1)),
        (1100, 100, 150, many, (False, 95.0)),
        (1000, 0, 50, many, (False, 95.0)),
        # A few bad articles are always allowed, a job without par2 might still succeed
        (1100, 100, 500, few, (True, 100.2)),
        # Nothing but par2
        (100, 100, 0, many, (True, 100.2)),
    ):
        nzo.bytes, nzo.bytes_par2, nzo.bytes_missing, nzo.bad_articles = size, par2, missing, bad_articles
        assert nzo.check_availability_ratio() == (expected[0], pytest.approx(expected[1])), (size, par2, missing)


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
        nzf.set_par2("myset", blocks)
        # An article left outstanding, so the file does not count as downloaded
        article = Article("<p-%s>" % name, 100, nzf)
        nzf.articles[article] = article
        nzf.decodetable.append(article)
        return nzf

    def _make_downloading(self, nzo: NzbObject, failed_articles=()) -> NzbFile:
        """Have file1.rar still downloading, instead of finished"""
        nzo.finished_files.pop(0)
        nzf = self._make_nzf(nzo, "file1.rar", failed_articles)
        nzo.files.append(nzf)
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

    def test_missing_par2_is_not_missing_data(self):
        """Without par2 the files of the job can still be complete"""
        nzo = self._make_nzo()
        nzo.remove_article(nzo.extrapars["myset"][0].decodetable[0], False)
        assert nzo.bytes_missing == 0
        nzo.remove_article(self._make_downloading(nzo).decodetable[0], False)
        assert nzo.bytes_missing == self.ARTICLE_SIZE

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
        assert (small.blocks, large.blocks) == (3, 20)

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

    def test_direct_unpack_leaves_the_par2_set_of_a_volume_alone(self):
        """Volumes stay among the files of the job when all par2 files are downloaded"""
        nzo = self._make_nzo(failed_articles=(0, 1, 2, 3))
        self._make_volumes(nzo, {"myset.vol00+20.par2": 20 * (self.BLOCKSIZE + 68) + 100, "myset.part03.rar": 100})
        DirectUnpacker(nzo)
        with (
            mock.patch.object(sabnzbd.cfg.enable_all_par, "get", return_value=True),
            mock.patch.object(sabnzbd.cfg.enable_par_cleanup, "get", return_value=False),
        ):
            nzo.postpone_pars("myset")
        assert not nzo.extrapars["myset"]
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
        downloading = self._make_downloading(nzo, failed_articles)
        if change:
            change(downloading)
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
        self._make_downloading(nzo, failed_articles=(0, 1, 2, 3))
        nzo.extrapars["myset"] = nzo.extrapars["myset"][:1]
        assert nzo.blocks_beyond_recovery() is False

    def test_a_failed_article_adds_par2_before_its_file_finishes(self):
        nzo = self._make_nzo()
        downloading = self._make_downloading(nzo)
        failed, outstanding = downloading.decodetable[:2]
        downloading.articles = {failed: failed, outstanding: outstanding}
        with mock.patch.object(nzo, "prospective_add") as prospective_add:
            nzo.remove_article(failed, False)
        prospective_add.assert_called_once_with(downloading)

    def test_failed_articles_add_par2_at_most_once_per_interval(self):
        nzo = self._make_nzo()
        downloading = self._make_downloading(nzo)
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
        downloading = self._make_downloading(nzo)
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
