#!/usr/bin/env python3
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest


IMPORTER = Path(__file__).resolve().parents[1] / "pkg/nslaunch/brave-profile-ca-import.py"
TRUSTED = bytes.fromhex("0a020803")
DISTRUSTED = bytes.fromhex("0a020802")


class ManagedCertificatesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = tempfile.TemporaryDirectory()
        cls.authorities = {}
        directory = Path(cls.fixture.name)
        for name in ("first", "second", "unrelated"):
            pem = directory / (name + ".pem")
            subprocess.run([
                "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                "-noenc", "-keyout", str(directory / (name + ".key")), "-out", str(pem),
                "-days", "2", "-subj", "/CN=Managed-Test-" + name,
                "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign",
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            der = subprocess.check_output(["openssl", "x509", "-in", str(pem), "-outform", "DER"])
            cls.authorities[name] = (hashlib.sha256(der).hexdigest(), der, TRUSTED)
            archive = directory / (name + ".tgz")
            with tarfile.open(archive, "w:gz") as output:
                output.add(pem, arcname=name + ".pem")

    @classmethod
    def tearDownClass(cls):
        cls.fixture.cleanup()

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.profile = Path(self.directory.name) / "profile"
        self.database = self.profile / "Default/ServerCertificate"
        self.state = self.profile / "Default/ServerCertificate.managed.json"
        self.pending = self.profile / "Default/ServerCertificate.managed.pending.json"

    def command(self, authority):
        archive = Path(self.fixture.name) / (authority + ".tgz")
        return [
            sys.executable, str(IMPORTER), "--managed", "--user-data-dir", str(self.profile),
            "--archive", str(archive), "--archive-sha256", hashlib.sha256(archive.read_bytes()).hexdigest(),
        ]

    def apply(self, authority):
        result = subprocess.run(self.command(authority), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def rows(self):
        with sqlite3.connect(self.database) as database:
            return set(database.execute("SELECT sha256hash_hex,der_cert,trust_settings FROM certificates"))

    def backups(self):
        return list(self.database.parent.glob("ServerCertificate.before-managed-*.sqlite"))

    def test_empty_profile_and_repeat_are_idempotent(self):
        self.apply("first")
        self.assertEqual(self.rows(), {self.authorities["first"]})
        for path in (self.database, self.state):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in (self.database, self.state)}
        backups = self.backups()
        self.apply("first")
        for path, expected in before.items():
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), expected)
        self.assertEqual(self.backups(), backups)
        self.assertFalse(self.pending.exists())

    def test_replacement_revokes_managed_and_preserves_unrelated(self):
        self.apply("first")
        with sqlite3.connect(self.database) as database:
            database.execute("INSERT INTO certificates VALUES(?,?,?)", self.authorities["unrelated"])
        self.apply("second")
        self.assertEqual(self.rows(), {self.authorities["second"], self.authorities["unrelated"]})
        self.assertEqual(len(self.backups()), 1)
        self.assertEqual(self.backups()[0].stat().st_mode & 0o777, 0o600)
        with sqlite3.connect(self.backups()[0]) as backup:
            self.assertEqual(set(backup.execute("SELECT sha256hash_hex FROM certificates")), {
                (self.authorities["first"][0],), (self.authorities["unrelated"][0],),
            })

    def test_matching_existing_certificate_is_adopted_by_declared_policy(self):
        self.apply("first")
        self.state.unlink()
        self.apply("first")
        self.apply("second")
        self.assertEqual(self.rows(), {self.authorities["second"]})

    def test_conflicting_unmanaged_trust_is_not_overwritten(self):
        self.apply("first")
        self.state.unlink()
        with sqlite3.connect(self.database) as database:
            database.execute("UPDATE certificates SET trust_settings=?", (DISTRUSTED,))
        before = self.database.read_bytes()
        result = subprocess.run(self.command("first"), capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("trust differs", result.stderr)
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual(self.backups(), [])

    def test_locked_profile_allows_noop_but_refuses_changes(self):
        self.apply("first")
        (self.profile / "SingletonLock").symlink_to("fixture-lock")
        before = self.database.read_bytes()
        self.apply("first")
        result = subprocess.run(self.command("second"), capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("locked", result.stderr)
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual(self.backups(), [])

    def test_launcher_preserves_child_option_terminator_and_arguments(self):
        directory = Path(self.directory.name)
        child = directory / "child.py"
        child.write_text('''import json
from pathlib import Path
import sys
Path(sys.argv[1]).write_text(json.dumps(sys.argv[2:]))
''')
        forwarded = ["--", "argument with spaces", "--managed", "literal;not-a-shell-command"]
        for index, launch in enumerate((["--launch", sys.executable], ["--launch=" + sys.executable])):
            with self.subTest(launch=launch):
                output = directory / f"arguments-{index}.json"
                command = self.command("first") + launch + [str(child), str(output), *forwarded]
                result = subprocess.run(command, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertTrue(output.is_file(), "child command did not execute for this launch form")
                self.assertEqual(json.loads(output.read_text()), forwarded)

    def test_launch_requires_a_command_before_mutating_profile(self):
        for launch in ("--launch", "--launch="):
            with self.subTest(launch=launch):
                result = subprocess.run(self.command("first") + [launch], capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("--launch requires", result.stderr)
                self.assertFalse(self.profile.exists())

    def test_digest_and_missing_archive_fail_before_creating_profile(self):
        command = self.command("first")
        command[-1] = "0" * 64
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SHA-256", result.stderr)
        self.assertFalse(self.profile.exists())
        command = self.command("first")
        command[command.index("--archive") + 1] = str(Path(self.directory.name) / "missing.tgz")
        self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)
        self.assertFalse(self.profile.exists())

    def test_unknown_schema_is_not_repaired(self):
        self.apply("first")
        with sqlite3.connect(self.database) as database:
            database.execute("UPDATE meta SET value='2' WHERE key='version'")
        before = self.database.read_bytes()
        result = subprocess.run(self.command("first"), capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Unsupported", result.stderr)
        self.assertEqual(self.database.read_bytes(), before)

    def test_pending_ownership_recovers_before_or_after_database_commit(self):
        for committed in (False, True):
            with self.subTest(committed=committed):
                self.apply("first")
                hashes = sorted([self.authorities["first"][0], self.authorities["second"][0]])
                self.pending.write_text(json.dumps({"version": 1, "owned": hashes}))
                if committed:
                    with sqlite3.connect(self.database) as database:
                        database.execute("DELETE FROM certificates")
                        database.execute("INSERT INTO certificates VALUES(?,?,?)", self.authorities["second"])
                self.apply("first")
                self.assertEqual(self.rows(), {self.authorities["first"]})
                self.assertFalse(self.pending.exists())
                self.assertEqual(json.loads(self.state.read_text())["owned"], [self.authorities["first"][0]])

    def test_concurrent_preparation_serializes(self):
        first = subprocess.Popen(self.command("first"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        second = subprocess.Popen(self.command("first"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        first_output = first.communicate(timeout=15)
        second_output = second.communicate(timeout=15)
        self.assertEqual(first.returncode, 0, str(first_output))
        self.assertEqual(second.returncode, 0, str(second_output))
        self.assertEqual(self.rows(), {self.authorities["first"]})
        self.assertFalse(self.pending.exists())

    def test_launcher_allows_second_launch_and_preserves_profile_lock(self):
        marker = Path(self.directory.name) / "started"
        release = Path(self.directory.name) / "release"
        browser = Path(self.directory.name) / "browser.py"
        browser.write_text('''import os
from pathlib import Path
import sys
import time
profile, marker, release = map(Path, sys.argv[1:])
lock = profile / "SingletonLock"
if os.path.lexists(lock):
    sys.exit(0)
lock.symlink_to("fixture-lock")
marker.touch()
while not release.exists():
    time.sleep(0.01)
lock.unlink()
''')
        launch = ["--launch", sys.executable, str(browser), str(self.profile), str(marker), str(release)]
        first = subprocess.Popen(self.command("first") + launch, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            import time
            deadline = time.monotonic() + 10
            while not marker.exists() and first.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(marker.exists(), "browser did not start")
            second = subprocess.run(self.command("first") + launch, capture_output=True, text=True, timeout=10)
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            changed = subprocess.run(self.command("second") + launch, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(changed.returncode, 0)
            self.assertTrue(os.path.lexists(self.profile / "SingletonLock"))
        finally:
            release.touch()
            output = first.communicate(timeout=10)
        self.assertEqual(first.returncode, 0, str(output))

    def test_terminating_launcher_stops_its_browser_child(self):
        import time

        directory = Path(self.directory.name)
        marker = directory / "started"
        release = directory / "release"
        browser = directory / "signal-browser.py"
        browser.write_text('''from pathlib import Path
import signal
import sys
import time
profile, marker, release = map(Path, sys.argv[1:])
def stop(signum, frame):
    raise SystemExit(0)
signal.signal(signal.SIGTERM, stop)
lock = profile / "SingletonLock"
lock.symlink_to("fixture-lock")
marker.touch()
try:
    while not release.exists():
        time.sleep(0.01)
finally:
    lock.unlink()
''')
        wrapper = directory / "browser-wrapper.py"
        wrapper.write_text('''import subprocess
import sys
subprocess.call(sys.argv[1:])
''')
        command = self.command("first") + ["--launch", sys.executable, str(wrapper), sys.executable, str(browser), str(self.profile), str(marker), str(release)]
        launcher = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            while not marker.exists() and launcher.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(marker.exists(), "browser did not start")
            launcher.terminate()
            deadline = time.monotonic() + 2
            while os.path.lexists(self.profile / "SingletonLock") and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(os.path.lexists(self.profile / "SingletonLock"), "browser child survived launcher termination")
        finally:
            release.touch()
            launcher.communicate(timeout=10)
        self.assertEqual(launcher.returncode, 143)

    def test_ca_labels_in_leaf_subject_do_not_make_it_a_ca(self):
        directory = Path(self.directory.name)
        leaf = directory / "leaf.pem"
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
            "-noenc", "-keyout", str(directory / "leaf.key"), "-out", str(leaf),
            "-days", "2", "-subj", "/CN=CA:TRUE Certificate Sign",
            "-addext", "basicConstraints=critical,CA:FALSE",
            "-addext", "keyUsage=critical,digitalSignature",
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        archive = directory / "leaf.tgz"
        with tarfile.open(archive, "w:gz") as output:
            output.add(leaf, arcname="leaf.pem")
        command = self.command("first")
        command[command.index("--archive") + 1] = str(archive)
        command[-1] = hashlib.sha256(archive.read_bytes()).hexdigest()
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("not a certificate-signing CA", result.stderr)
        self.assertFalse(self.database.exists())

    def test_running_browser_can_hold_exclusive_sqlite_lock(self):
        self.apply("first")
        (self.profile / "SingletonLock").symlink_to("fixture-lock")
        with sqlite3.connect(self.database) as browser:
            browser.execute("PRAGMA locking_mode=EXCLUSIVE")
            browser.execute("BEGIN EXCLUSIVE")
            browser.commit()
            self.apply("first")

    def test_secondary_start_keeps_mutex_until_old_lock_is_replaced(self):
        import fcntl
        import time

        self.apply("first")
        lock = self.profile / "SingletonLock"
        lock.symlink_to("old-browser")
        directory = Path(self.directory.name)
        started = directory / "started"
        acquire = directory / "acquire"
        release = directory / "release"
        browser = directory / "delayed-browser.py"
        browser.write_text('''from pathlib import Path
import sys
import time
profile, started, acquire, release = map(Path, sys.argv[1:])
started.touch()
while not acquire.exists():
    time.sleep(0.01)
lock = profile / "SingletonLock"
lock.symlink_to("new-browser")
while not release.exists():
    time.sleep(0.01)
lock.unlink()
''')
        command = self.command("first") + ["--launch", sys.executable, str(browser), str(self.profile), str(started), str(acquire), str(release)]
        child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            while not started.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(started.exists(), "secondary browser did not start")
            lock.unlink()
            with (self.profile / ".netbird-profile.lock").open("rb") as mutex:
                try:
                    fcntl.flock(mutex, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    held = True
                else:
                    held = False
                    fcntl.flock(mutex, fcntl.LOCK_UN)
            self.assertTrue(held, "preparation mutex released before the secondary browser was ready")
        finally:
            acquire.touch()
            release.touch()
            output = child.communicate(timeout=10)
        self.assertEqual(child.returncode, 0, str(output))


if __name__ == "__main__":
    unittest.main()
