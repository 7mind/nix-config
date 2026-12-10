#!/usr/bin/env python3
import fcntl
import os
from pathlib import Path
import runpy
import stat
import subprocess
import sys
import tempfile
import unittest


HELPER = Path(__file__).resolve().parents[1] / "pkg/nslaunch/chromium-profile-migrate.py"


# Behavioral / Active / Effectual / Good Communication: the real Linux filesystem
# and flock semantics are the behavior under test; no substitute adapter is useful.
class ChromiumProfileMigrationTest(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.directory = Path(fixture.name).resolve()
        self.source = self.directory / "old profile"
        self.source.mkdir()
        self.parent = self.directory / "fake home" / "BraveSoftware"
        self.parent.mkdir(parents=True, mode=0o700)
        self.destination = self.parent / "new profile"

    def run_helper(self, source=None, destination=None):
        return subprocess.run(
            [sys.executable, str(HELPER), str(self.source if source is None else source),
             str(self.destination if destination is None else destination)],
            capture_output=True, text=True, timeout=10,
        )

    def assert_rejected(self, diagnostic, source=None, destination=None):
        result = self.run_helper(source, destination)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(diagnostic, result.stderr)

    def test_copies_profile_without_top_level_instance_files(self):
        local_state = b'{"profile":{"last_used":"Default"}}'
        source_state = self.source / "Local State"
        source_state.write_bytes(local_state)
        nested = self.source / "Default" / "Network"
        nested.mkdir(parents=True)
        (nested / "Cookies").write_bytes(b"\x00\x01\xff")
        (nested / "SingletonCookie").write_bytes(b"a nested regular file")
        (self.source / "Profile 1").mkdir()
        launcher_lock = self.source / ".isolated-instance.lock"
        launcher_lock.write_bytes(b"12345\n")
        (self.source / "SingletonCookie").symlink_to(self.directory / "outside")
        (self.source / "SingletonSocket").symlink_to(self.directory / "outside")
        (self.source / "DevToolsActivePort").write_bytes(b"12345\n")
        old_lock_info = launcher_lock.stat()
        for path in (source_state, self.source, nested):
            os.utime(path, (1_500_000_000, 1_600_000_000))

        result = self.run_helper()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(set(self.parent.iterdir()), {self.destination})
        self.assertEqual({p.name for p in self.destination.iterdir()}, {"Local State", "Default", "Profile 1"})
        copied_state = self.destination / "Local State"
        self.assertEqual(copied_state.read_bytes(), local_state)
        self.assertEqual(copied_state.stat().st_mtime, 1_600_000_000)
        for path in (source_state, self.source, nested):
            self.assertEqual(path.stat().st_atime, 1_500_000_000)
        self.assertEqual((self.destination / "Default/Network/Cookies").read_bytes(), b"\x00\x01\xff")
        self.assertEqual((self.destination / "Default/Network/SingletonCookie").read_bytes(), b"a nested regular file")
        self.assertEqual(list((self.destination / "Profile 1").iterdir()), [])
        self.assertEqual(stat.S_IMODE(self.destination.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(copied_state.stat().st_mode), 0o600)
        self.assertEqual(launcher_lock.read_bytes(), b"12345\n")
        self.assertEqual(launcher_lock.stat().st_mtime_ns, old_lock_info.st_mtime_ns)
        self.assertEqual(source_state.read_bytes(), local_state)
        self.assertEqual((self.source / "SingletonSocket").readlink(), self.directory / "outside")

    def test_copies_slack_profile_without_replacing_source_or_destination(self):
        host_home = self.directory / "desktop home"
        isolated_home = self.directory / "isolated Slack home"
        source = host_home / ".config/Slack"
        destination = isolated_home / ".config/Slack"
        files = {
            "Preferences": b'{"spellcheck":{"dictionaries":["en-US"]}}',
            "storage/slack-workspaces": b'[{"url":"https://example.invalid"}]',
            "Local Storage/leveldb/000003.log": b"\x00\x01\xff",
        }
        for name, content in files.items():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        keyring = host_home / ".local/share/keyrings/login.keyring"
        keyring.parent.mkdir(parents=True)
        keyring.write_bytes(b"not profile data")
        destination.parent.mkdir(parents=True, mode=0o700)
        source_inode = source.stat().st_ino

        result = self.run_helper(source, destination)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(set(isolated_home.iterdir()), {destination.parent})
        self.assertEqual(set(destination.parent.iterdir()), {destination})
        self.assertEqual(
            {path.relative_to(destination).as_posix() for path in destination.rglob("*") if path.is_file()},
            set(files),
        )
        for name, content in files.items():
            self.assertEqual((destination / name).read_bytes(), content)
        destination_inode = destination.stat().st_ino
        preferences = destination / "Preferences"
        preferences.write_bytes(b'{"spellcheck":{"dictionaries":["en-GB"]}}')

        self.assert_rejected("Destination already exists", source, destination)
        self.assertEqual(destination.stat().st_ino, destination_inode)
        self.assertEqual(preferences.read_bytes(), b'{"spellcheck":{"dictionaries":["en-GB"]}}')
        self.assertEqual(source.stat().st_ino, source_inode)
        for name, content in files.items():
            self.assertEqual((source / name).read_bytes(), content)
        self.assertEqual(keyring.read_bytes(), b"not profile data")

    def test_does_not_create_a_missing_launcher_lock(self):
        result = self.run_helper()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(list(self.source.iterdir()), [])
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_refuses_launcher_lock_held_by_another_process(self):
        lock = self.source / ".isolated-instance.lock"
        lock.write_bytes(b"12345\n")
        with lock.open("rb") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assert_rejected(".isolated-instance.lock is held")
        self.assertEqual(lock.read_bytes(), b"12345\n")
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_refuses_any_chromium_singleton_lock_without_removing_it(self):
        lock = self.source / "SingletonLock"
        lock.write_text("stale-looking")
        self.assert_rejected("SingletonLock exists")
        self.assertEqual(lock.read_text(), "stale-looking")
        lock.unlink()
        lock.symlink_to("missing-host-12345")
        self.assert_rejected("SingletonLock exists")
        self.assertEqual(lock.readlink(), Path("missing-host-12345"))
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_refuses_a_symlink_launcher_lock(self):
        lock = self.source / ".isolated-instance.lock"
        lock.symlink_to("missing")
        self.assert_rejected(".isolated-instance.lock")
        self.assertTrue(lock.is_symlink())
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_refuses_linked_source_or_destination_parent(self):
        link = self.directory / "alias"
        link.symlink_to(self.source, target_is_directory=True)
        self.assert_rejected("without symlinks", source=link)
        nested = self.source / "Default"
        nested.mkdir()
        self.assert_rejected("without symlinks", source=link / nested.name)
        self.assert_rejected("without symlinks", destination=link / "new")
        self.assertEqual(list(self.parent.iterdir()), [])
        self.assertEqual(list(self.source.iterdir()), [nested])

    def test_refuses_existing_destination_including_dangling_symlink(self):
        self.destination.mkdir()
        inode = self.destination.stat().st_ino
        self.assert_rejected("Destination already exists")
        self.assertEqual(self.destination.stat().st_ino, inode)
        self.destination.rmdir()
        self.destination.symlink_to("missing")
        self.assert_rejected("Destination already exists")
        self.assertEqual(self.destination.readlink(), Path("missing"))
        self.assertEqual(set(self.parent.iterdir()), {self.destination})

    def test_refuses_destination_inside_source_or_nonprivate_parent(self):
        self.assert_rejected("inside the source profile", destination=self.source / "new")
        self.assertEqual(list(self.source.iterdir()), [])
        self.parent.chmod(0o755)
        self.assert_rejected("Destination parent must be private")
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_requires_absolute_paths(self):
        self.assert_rejected("explicit absolute paths", source="old")
        self.assert_rejected("explicit absolute paths", destination="new")
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_unsupported_nested_entries_leave_no_staging_or_destination(self):
        nested = self.source / "Default"
        nested.mkdir()
        (nested / "Preferences").write_text("{}")
        unsupported = nested / "unsupported"
        unrelated = self.directory / "outside"
        unrelated.write_bytes(b"untouched")
        unsupported.symlink_to(unrelated)
        self.assert_rejected("symlink or special file")
        self.assertTrue(unsupported.is_symlink())
        self.assertEqual(list(self.parent.iterdir()), [])
        unsupported.unlink()
        os.mkfifo(unsupported)
        self.assert_rejected("symlink or special file")
        self.assertTrue(stat.S_ISFIFO(unsupported.lstat().st_mode))
        self.assertEqual(list(self.parent.iterdir()), [])
        self.assertEqual(unrelated.read_bytes(), b"untouched")

    def test_publish_does_not_replace_a_late_empty_directory(self):
        # Exercise the actual publication syscall with a collision after staging,
        # without racing the CLI against a timer or mocking filesystem behavior.
        publish = runpy.run_path(str(HELPER))["publish"]
        with tempfile.TemporaryDirectory(dir=self.parent) as staged:
            staging = Path(staged)
            (staging / "Local State").write_bytes(b"new")
            self.destination.mkdir()
            inode = self.destination.stat().st_ino
            with self.assertRaises(FileExistsError):
                publish(staging, self.destination)
            self.assertEqual(self.destination.stat().st_ino, inode)
            self.assertEqual(list(self.destination.iterdir()), [])
            self.assertEqual((staging / "Local State").read_bytes(), b"new")


if __name__ == "__main__":
    unittest.main()
