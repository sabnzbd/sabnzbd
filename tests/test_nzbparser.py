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
tests.test_nzbparser - Tests of basic NZB parsing
"""

import io
import os
import random
from unittest import mock

import pytest
import rars
from tests.testhelper import SAB_CACHE_DIR, SAB_DATA_DIR, create_and_read_nzb_fp
import sabnzbd.nzbparser as nzbparser
from sabnzbd.nzb import NzbObject
from sabnzbd.filesystem import save_compressed


@pytest.mark.usefixtures("clean_cache_dir")
class TestNzbParser:
    @pytest.mark.config({"download_dir": SAB_CACHE_DIR})
    def test_nzbparser(self):
        nzo = NzbObject("test_basic")
        # Create test file
        metadata = {"category": "test", "password": "testpass"}
        nzb_fp = create_and_read_nzb_fp("..", metadata=metadata)

        # Create folder and save compressed NZB like SABnzbd would do
        save_compressed(SAB_CACHE_DIR, "test", nzb_fp)
        nzb_file = os.path.join(SAB_CACHE_DIR, "test.nzb.gz")
        assert os.path.exists(nzb_file)

        # Files we expect
        test_dir = os.path.normpath(os.path.join(SAB_DATA_DIR, ".."))
        expected_files = [fl for fl in os.listdir(test_dir) if os.path.isfile(os.path.join(test_dir, fl))]
        expected_files.sort()
        assert expected_files

        # Parse the file
        nzbparser.nzbfile_parser(nzb_file, nzo)

        # Compare filenames
        resulting_files = [nzf.filename for nzf in nzo.files]
        resulting_files.sort()
        assert resulting_files == expected_files

        # Compare sizes
        expected_sizes = [os.path.getsize(os.path.join(test_dir, fl)) for fl in expected_files]
        expected_sizes.sort()
        resulting_sizes = [nzf.bytes for nzf in nzo.files]
        resulting_sizes.sort()
        assert resulting_sizes == expected_sizes

        # Check meta-data
        for field in metadata:
            assert [metadata[field]] == nzo.meta[field]

    def test_corrupt_nzb_in_rar_archive(self, tmp_path):
        builder = rars.RarBuilder(level=0)
        builder.add_bytes(random.Random(1).randbytes(5000), "job.nzb")
        archive = os.fspath(builder.write(os.path.join(tmp_path, "job.rar"))[0])
        with open(archive, "r+b") as file:
            file.seek(-2000, os.SEEK_END)
            byte = file.read(1)
            file.seek(-1, os.SEEK_CUR)
            file.write(bytes([byte[0] ^ 0xFF]))

        result, nzo_ids = nzbparser.process_nzb_archive_file("job.rar", archive, keep=True)

        assert result == nzbparser.AddNzbFileResult.ERROR
        assert nzo_ids == []

    def test_rar_archive_missing_later_volumes_imports_from_the_first(self, tmp_path):
        builder = rars.RarBuilder(level=0, volume_size=16384)
        builder.add_bytes(b"<nzb/>", "first.nzb")
        builder.add_bytes(random.Random(1).randbytes(60000), "large.nfo")
        volumes = builder.write(os.path.join(tmp_path, "job.part01.rar"))
        for volume in volumes[1:]:
            os.remove(volume)

        with mock.patch.object(nzbparser, "NzbObject"), mock.patch("sabnzbd.NzbQueue", create=True) as queue:
            queue.add.return_value = "SABnzbd_nzo_first"
            result, nzo_ids = nzbparser.process_nzb_archive_file("job.rar", os.fspath(volumes[0]), keep=True)

        assert result == nzbparser.AddNzbFileResult.OK
        assert nzo_ids == ["SABnzbd_nzo_first"]

    @pytest.mark.config({"download_dir": SAB_CACHE_DIR})
    def test_unusual_segments(self):
        segments = "".join(
            f'<segment bytes="{size}" number="{number}">{article_id}</segment>'
            for article_id, number, size in (
                ("five", 5, 100),
                ("one", 1, 100),
                ("two", 2, 100),
                # Duplicates, only the one that is another article counts as bad
                ("one", 1, 100),
                ("other", 2, 100),
                ("empty", 3, 0),
                ("too-large", 4, 8 * 1024 * 1024),
                ("no-size", 6, ""),
                # Not possible as yEnc part
                ("negative", -1, 100),
                ("huge", 10**20, 100),
            )
        )
        nzb = f"""<nzb>
            <file subject="foo.bin" date="1000000000"><segments>{segments}</segments></file>
            <file subject="nothing.bin" date="1"><segments><segment bytes="0" number="1">a</segment></segments></file>
            <file subject="bar.par2" date="1000000200"><segments><segment bytes="7" number="1">b</segment></segments></file>
        </nzb>"""
        save_compressed(SAB_CACHE_DIR, "segments", io.BytesIO(nzb.encode()))
        nzo = NzbObject("test_segments")
        nzbparser.nzbfile_parser(os.path.join(SAB_CACHE_DIR, "segments.nzb.gz"), nzo)

        foo, bar = nzo.files
        foo.finish_import()
        assert [(article.article, article.partnum) for article in foo.decodetable] == [
            ("negative", None),
            ("one", 1),
            ("two", 2),
            ("five", 5),
            ("huge", None),
        ]
        assert (foo.bytes, bar.bytes, nzo.bytes, nzo.bytes_par2) == (500, 7, 507, 7)
        assert nzo.nzo_info == {"duplicate_articles": 1, "bad_articles": 3}
        assert nzo.avg_stamp == 1000000100
        # Of the article IDs, in the order of the NZB
        assert nzo.md5sum == "47d8275f6402ad7155fcfb88f8fb734b"
