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
tests.test_config - Tests of config methods
"""

import io
import os
import shutil
import time
import zipfile

import configobj
import pytest

import sabnzbd
import sabnzbd.cfg
import sabnzbd.database
from sabnzbd import config, filesystem
from sabnzbd.constants import (
    BYTES_FILE_NAME,
    CONFIG_BACKUP_FILES,
    CONFIG_BACKUP_HTTPS,
    DB_HISTORY_NAME,
    DEF_HTTPS_CERT_FILE,
    DEF_HTTPS_KEY_FILE,
    DEF_INI_FILE,
)
from sabnzbd.filesystem import long_path
from tests.testhelper import SAB_CACHE_DIR, SAB_COMPLETE_DIR, SAB_DATA_DIR

DEF_CHAIN_FILE = "server.chain"

# Stand-in for the SQLite online backup of the history database. This test only
# fabricates history1.db as a file, while a real snapshot needs a live database
# and connection pool, so history_db_snapshot is patched to return these bytes.
# The snapshot itself is tested in tests/test_database.py.
FAKE_HISTORY_SNAPSHOT = b"fake history database snapshot"


class TestOptions:
    test_section = "test_section"
    test_keyword = "test_keyword"

    def test_base_option(self):
        test_option = config.Option(self.test_section, self.test_keyword)
        assert test_option.section == self.test_section
        assert test_option.keyword == self.test_keyword
        assert test_option.section in config.CONFIG.database
        assert test_option.keyword in config.CONFIG.database[test_option.section]
        assert config.CONFIG.database[test_option.section][test_option.keyword] == test_option

    def test_option_list(self):
        option = config.OptionList(self.test_section, self.test_keyword)
        for value, expected in (
            ("http://a.test http://b.test", ["http://a.test", "http://b.test"]),
            ("a b, c", ["a b", "c"]),
            ('"a, b" c', ['"a, b"', "c"]),
            (["a b"], ["a b"]),
        ):
            option.set(value)
            assert option() == expected, value

    def test_sort_type_is_a_number(self):
        """Also if it was read from the INI file"""
        assert config.ConfigSorter("sorter", {"sort_type": ["1", "3"]}).get_dict()["sort_type"] == [1, 3]

    def test_option_dir_without_a_value(self, tmp_path):
        option = config.OptionDir(self.test_section, self.test_keyword, str(tmp_path))
        assert option.set(None, create=True) is None
        assert option() == str(tmp_path)

    def test_non_public(self):
        test_option = config.Option(self.test_section, self.test_keyword, public=True)
        assert test_option.get_dict() == {self.test_keyword: None}
        assert test_option.get_dict(for_public_api=False) == {self.test_keyword: None}

        test_option = config.Option(self.test_section, self.test_keyword, public=False)
        assert test_option.get_dict() == {self.test_keyword: None}
        assert test_option.get_dict(for_public_api=True) == {}

        # Password is special when using for_public_api
        test_option = config.OptionPassword(self.test_section, self.test_keyword, default_val="test_password")
        assert test_option.get_dict() == {self.test_keyword: "test_password"}
        assert test_option.get_dict(for_public_api=True) == {self.test_keyword: "**********"}


@pytest.mark.usefixtures("clean_cache_dir")
class TestConfig:
    @staticmethod
    def create_zip(files: dict[str, str | bytes]) -> bytes:
        with io.BytesIO() as zip_buffer:
            with zipfile.ZipFile(zip_buffer, "w") as zip_ref:
                for filename, content in files.items():
                    zip_ref.writestr(filename, content)
            return zip_buffer.getvalue()

    @staticmethod
    def read_files(folder: str) -> dict[str, bytes]:
        files = {}
        for filename in os.listdir(folder):
            with open(os.path.join(folder, filename), "rb") as fp:
                files[filename] = fp.read()
        return files

    def create_and_verify_backup(self, admin_dir: str, must_haves: list[str]):
        # The HTTPS files are stored with a fixed name, wherever they come from
        expected = {}
        for basename in must_haves:
            path = os.path.join(admin_dir, basename)
            if setting := CONFIG_BACKUP_HTTPS.get(basename):
                path = getattr(sabnzbd.cfg, setting).get_path()
            with open(path, "rb") as fp:
                expected[basename] = fp.read()
        if DB_HISTORY_NAME in must_haves:
            # Stored as an online snapshot, not a raw file copy
            expected[DB_HISTORY_NAME] = FAKE_HISTORY_SNAPSHOT

        config_backup_path = config.create_config_backup()
        assert sabnzbd.__version__ in config_backup_path
        assert time.strftime("%Y.%m.%d_%H") in config_backup_path
        with open(config_backup_path, "rb") as fp:
            backup = fp.read()
        # Purge the backup file to prevent collisions
        os.unlink(config_backup_path)
        assert config.validate_config_backup(backup)
        with zipfile.ZipFile(io.BytesIO(backup)) as zip_ref:
            assert {name: zip_ref.read(name) for name in zip_ref.namelist()} == expected

        # Restore into an empty admin dir, while keeping the original one and the settings
        stowed_admin = os.path.join(SAB_CACHE_DIR, "stowed_admin")
        os.rename(admin_dir, stowed_admin)
        os.mkdir(admin_dir)
        if DB_HISTORY_NAME in must_haves:
            # Leftovers of the replaced database, which SQLite would apply to the restored one
            for suffix in ("-wal", "-shm"):
                with open(os.path.join(admin_dir, DB_HISTORY_NAME + suffix), "wb") as fp:
                    fp.write(b"stale")
        settings = {setting: getattr(sabnzbd.cfg, setting)() for setting in CONFIG_BACKUP_HTTPS.values()}

        config.restore_config_backup(backup)

        restored = self.read_files(admin_dir)
        # Saved again after the restore, so not the same as in the backup
        restored_ini = restored.pop(DEF_INI_FILE).decode()
        restored.pop(DEF_INI_FILE + ".bak", None)
        del expected[DEF_INI_FILE]
        assert restored == expected
        for basename, setting in CONFIG_BACKUP_HTTPS.items():
            if basename in must_haves:
                # Points to the restored file
                assert getattr(sabnzbd.cfg, setting)() == basename
                assert f"\n{setting} = {basename}\n" in restored_ini.replace("\r\n", "\n")

        for setting, value in settings.items():
            getattr(sabnzbd.cfg, setting).set(value)
        sabnzbd.config.save_config(True)
        shutil.rmtree(admin_dir)
        os.rename(stowed_admin, admin_dir)

    def test_validate_config_backup(self):
        """Validate basic dummy data"""
        assert not config.validate_config_backup(b"invalid")
        assert not config.validate_config_backup(self.create_zip({"dummyfile": "foobar"}))
        assert config.validate_config_backup(self.create_zip({DEF_INI_FILE: "foobar"}))

    @pytest.mark.config({"admin_dir": os.path.join(SAB_CACHE_DIR, "test_config_restore_newer")})
    def test_config_restore_newer_version(self):
        """Nothing should be restored if the settings in the backup cannot be used"""
        admin_dir = sabnzbd.cfg.admin_dir.get_path()
        config.read_config(os.path.join(admin_dir, DEF_INI_FILE))
        sabnzbd.cfg.cache_limit.set("456M")
        backup_ini = "__version__ = 99\n[misc]\ncache_limit = 123M\n"
        config.restore_config_backup(self.create_zip({DEF_INI_FILE: backup_ini, BYTES_FILE_NAME: "totals"}))
        assert sabnzbd.cfg.cache_limit() == "456M"
        assert not os.path.exists(os.path.join(admin_dir, BYTES_FILE_NAME))

    def test_only_save_changes(self, tmp_path):
        ini_path = tmp_path / DEF_INI_FILE
        # Nothing was read yet, so there is nowhere to save
        assert not config.save_config(force=True)
        config.read_config(str(ini_path))
        original = ini_path.read_bytes()
        assert config.save_config()
        assert ini_path.read_bytes() == original
        assert config.save_config(force=True)
        assert ini_path.read_bytes() != original

    def test_settings_survive_a_failed_save(self, tmp_path, monkeypatch):
        """For example when the disk is full"""
        ini_path = tmp_path / DEF_INI_FILE
        config.read_config(str(ini_path))
        sabnzbd.cfg.cache_limit.set("456M")
        assert config.save_config()
        saved = ini_path.read_bytes()

        def failing_write(_self):
            ini_path.write_bytes(b"[misc]")
            raise OSError

        monkeypatch.setattr(config.SABnzbdConfig, "write", failing_write)
        sabnzbd.cfg.cache_limit.set("789M")
        assert not config.save_config()
        assert ini_path.read_bytes() == saved

    @pytest.mark.config(
        {
            "admin_dir": os.path.join(SAB_CACHE_DIR, "test_config_restore_protected"),
            "local_ranges": ["10.0.0.0/8"],
        }
    )
    def test_config_restore_keeps_protected(self):
        """Protected settings cannot be changed remotely, so also not by restoring a backup"""
        admin_dir = sabnzbd.cfg.admin_dir.get_path()
        ini_path = os.path.join(admin_dir, DEF_INI_FILE)
        shutil.copyfile(os.path.join(SAB_DATA_DIR, "sabnzbd.basic.ini"), ini_path)
        config.read_config(ini_path)
        assert not sabnzbd.cfg.email_dir()
        assert sabnzbd.cfg.local_ranges() == ["10.0.0.0/8"]

        backup_ini = "[misc]\nemail_dir = %s\nlocal_ranges = 0.0.0.0/0,\ncache_limit = 123M\n" % SAB_COMPLETE_DIR
        config.restore_config_backup(self.create_zip({DEF_INI_FILE: backup_ini}))

        # Other settings are restored, the protected ones keep their current value
        assert sabnzbd.cfg.cache_limit() == "123M"
        assert not sabnzbd.cfg.email_dir()
        assert sabnzbd.cfg.local_ranges() == ["10.0.0.0/8"]
        # The backup's protected values never reach the INI on disk
        ini_on_disk = configobj.ConfigObj(ini_path, encoding="utf-8")
        assert ini_on_disk["misc"]["cache_limit"] == "123M"
        assert ini_on_disk["misc"].get("email_dir", "") == ""
        assert "0.0.0.0/0" not in ini_on_disk["misc"].get("local_ranges", [])

    @pytest.mark.parametrize(
        "par_option, threads, file_threads",
        [
            ("par_option = -t4 -T 2 -N", 4, 2),
            ("par_option = -T8", 0, 8),
            ("par_option = -N -v", 0, 0),
            ("par_option = -t4, -T2", 4, 2),
            ("par_option = -t3,", 3, 0),
            ("par_option = ", 0, 0),
            ("", 0, 0),
        ],
    )
    def test_par_option_conversion(self, tmp_path, par_option, threads, file_threads):
        ini_path = os.path.join(tmp_path, DEF_INI_FILE)
        with open(ini_path, "w") as ini:
            ini.write("[misc]\nconfig_conversion_version = 5\n%s\n" % par_option)
        config.read_config(ini_path)
        sabnzbd.cfg.config_conversions()
        assert sabnzbd.cfg.par2_threads() == threads
        assert sabnzbd.cfg.par2_file_threads() == file_threads
        assert sabnzbd.cfg.config_conversion_version() == 6
        assert "par_option" not in configobj.ConfigObj(ini_path, encoding="utf-8")["misc"]

    def test_par_option_conversion_without_misc_section(self, tmp_path):
        ini_path = os.path.join(tmp_path, DEF_INI_FILE)
        with open(ini_path, "w") as ini:
            ini.write("[logging]\n")
        config.read_config(ini_path)
        sabnzbd.cfg.config_conversion_version.set(5)
        sabnzbd.cfg.config_conversions()
        assert sabnzbd.cfg.config_conversion_version() == 6
        assert sabnzbd.cfg.par2_threads() == 0

    def test_remove_protected_options(self):
        ini_data = (
            b"__version__ = 19\n[misc]\nemail_dir = /tmp/templates\nlocal_ranges = 0.0.0.0/0,\n"
            b"inet_exposure = 5\ncache_limit = 1G\n"
        )
        result = config.CONFIG.remove_protected_options(ini_data)
        assert b"email_dir" not in result
        assert b"local_ranges" not in result
        assert b"inet_exposure" not in result
        assert b"cache_limit = 1G" in result
        assert b"__version__ = 19" in result

    @pytest.mark.config(
        {
            "admin_dir": os.path.join(SAB_CACHE_DIR, "test_config_backup"),
            "complete_dir": os.path.join(SAB_COMPLETE_DIR, "test_config_backup"),
        }
    )
    def test_config_backup(self, monkeypatch):
        """Combined tests for the config.{create,validate,restore}_config_backup functions"""
        monkeypatch.setattr(sabnzbd, "CONFIG_BACKUP_HTTPS_OK", [])
        monkeypatch.setattr(sabnzbd.database, "history_db_snapshot", lambda: FAKE_HISTORY_SNAPSHOT)

        # Prepare the basics
        admin_dir = sabnzbd.cfg.admin_dir.get_path()
        sabnzbd.cfg.set_root_folders2()
        ini_path = os.path.join(admin_dir, DEF_INI_FILE)
        shutil.copyfile(os.path.join(SAB_DATA_DIR, "sabnzbd.basic.ini"), ini_path)
        config.read_config(ini_path)
        filesystem.create_all_dirs(sabnzbd.cfg.complete_dir())

        # Create a backup and verify it has the expected files (ini only, as there are no admin and https config files)
        self.create_and_verify_backup(admin_dir, [DEF_INI_FILE])

        # Add other admin files that qualify for inclusion in backups
        for basename in CONFIG_BACKUP_FILES:
            with open(os.path.join(admin_dir, basename), "wb") as fp:
                fp.write(os.urandom(128))
        self.create_and_verify_backup(admin_dir, [DEF_INI_FILE, *CONFIG_BACKUP_FILES])

        # Add some useless files in the admin_dir
        for basename in ["totals3.sab", "Best.Movie.Ever.1951.240p.avi", "Rating.sab"]:
            with open(os.path.join(admin_dir, basename), "wb") as fp:
                fp.write(os.urandom(256))
        # None of these should appear in the backup
        self.create_and_verify_backup(admin_dir, [DEF_INI_FILE, *CONFIG_BACKUP_FILES])

        # Remove the extra admin files, but keep the useless ones around
        for basename in CONFIG_BACKUP_FILES:
            os.unlink(os.path.join(admin_dir, basename))

        # Generate fake HTTPS certificate and key files
        cert_file = os.path.join(admin_dir, DEF_HTTPS_CERT_FILE)
        key_file = os.path.join(admin_dir, DEF_HTTPS_KEY_FILE)
        for filepath in (cert_file, key_file):
            with open(filepath, "wb") as fp:
                fp.write(os.urandom(512))

        # Copy cert and key to create a second set of https config files outside the admin dir
        other_cert_file = long_path(os.path.join(SAB_CACHE_DIR, "foobar.mycert"))
        other_key_file = long_path(os.path.join(SAB_CACHE_DIR, "foobar.mykey"))
        shutil.copyfile(cert_file, other_key_file)
        shutil.copyfile(key_file, other_cert_file)

        # Imitate a mainstream https setup (cert and key present, but no chain file)
        sabnzbd.cfg.enable_https.set(True)
        sabnzbd.cfg.https_cert.set(DEF_HTTPS_CERT_FILE)
        sabnzbd.cfg.https_key.set(DEF_HTTPS_KEY_FILE)
        sabnzbd.config.save_config(True)
        assert not sabnzbd.cfg.https_chain()
        assert sabnzbd.CONFIG_BACKUP_HTTPS_OK == []

        # Results should remain the same, as we didn't fake the results of a startup with https enabled yet
        self.create_and_verify_backup(admin_dir, [DEF_INI_FILE])

        # Results should still remain the same, the startup data lists only bogus files
        sabnzbd.CONFIG_BACKUP_HTTPS_OK = ["/tmp/no.cert", "/lib/fuldstændig_falsk.nøgle", "/etc/存在しないファイル"]
        self.create_and_verify_backup(admin_dir, [DEF_INI_FILE])

        # Now pretend the program started with this config (note: full paths must be used for _OK)
        sabnzbd.CONFIG_BACKUP_HTTPS_OK = [cert_file, key_file]
        self.create_and_verify_backup(admin_dir, [DEF_INI_FILE, DEF_HTTPS_CERT_FILE, DEF_HTTPS_KEY_FILE])

        # Pretend some other files were loaded on startup instead
        sabnzbd.CONFIG_BACKUP_HTTPS_OK = [other_cert_file, other_key_file]
        # Files in the settings no longer match those in _OK; no https config should be in the backup
        self.create_and_verify_backup(admin_dir, [DEF_INI_FILE])

        # Set the full path to a key and cert file outside the admin dir
        sabnzbd.cfg.https_cert.set(other_cert_file)
        sabnzbd.cfg.https_key.set(other_key_file)
        sabnzbd.config.save_config(True)
        # Now the files should be included, albeit under the default names
        self.create_and_verify_backup(admin_dir, [DEF_INI_FILE, DEF_HTTPS_CERT_FILE, DEF_HTTPS_KEY_FILE])

        # Repeat with the "others" removed, so there's nothing (but the ini) left to include in the first place
        for f in (other_cert_file, other_key_file):
            os.unlink(f)
        self.create_and_verify_backup(admin_dir, [DEF_INI_FILE])

        # Make up a chain file
        chain_file = os.path.join(admin_dir, "ssl-chain.txt")
        shutil.copyfile(cert_file, chain_file)
        # Update the config and the startup record (mostly)
        sabnzbd.cfg.https_cert.set(cert_file)
        sabnzbd.cfg.https_key.set(key_file)
        sabnzbd.cfg.https_chain.set(chain_file)
        sabnzbd.config.save_config(True)
        sabnzbd.CONFIG_BACKUP_HTTPS_OK = [cert_file, key_file]

        # There may be a chain file now, but as long as it's not listed in _OK it should be excluded from the backup
        self.create_and_verify_backup(admin_dir, [DEF_INI_FILE, DEF_HTTPS_CERT_FILE, DEF_HTTPS_KEY_FILE])

        # Now it should be included
        sabnzbd.CONFIG_BACKUP_HTTPS_OK.append(chain_file)
        self.create_and_verify_backup(
            admin_dir, [DEF_INI_FILE, DEF_HTTPS_CERT_FILE, DEF_HTTPS_KEY_FILE, DEF_CHAIN_FILE]
        )

        # Same same but more lonely
        sabnzbd.CONFIG_BACKUP_HTTPS_OK = [chain_file, "/tmp/foobar.exe"]
        self.create_and_verify_backup(admin_dir, [DEF_INI_FILE, DEF_CHAIN_FILE])

        # Disabling https shouldn't make any difference as long as the evidence shows it was active on startup
        sabnzbd.cfg.enable_https.set(False)
        sabnzbd.config.save_config(True)
        self.create_and_verify_backup(admin_dir, [DEF_INI_FILE, DEF_CHAIN_FILE])
