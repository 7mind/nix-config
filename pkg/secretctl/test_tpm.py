import argparse
import fcntl
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tpm


MASTER = b"disposable master identity\n"
OTHER = b"wrong disposable master identity\n"
RECIPIENT = "age1masterkey"
TPM_RECIPIENT = "age1tpm1fakekey"
SEALED_ID = b"# Recipient: age1tpm1fakekey\nAGE-PLUGIN-TPM-1FAKEKEY\n"
BACKUP = b"encrypted backup placeholder\n"
CIPHERTEXT = b"new encrypted TPM placeholder\n"
PREVIOUS = b"old encrypted TPM placeholder\n"


@unittest.skipUnless(hasattr(os, "memfd_create"), "Linux TPM adapter")
class TpmTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.enrollment = self.root / "enrollment"
        self.backup = self.root / "backup.age"
        self.backup.write_bytes(BACKUP)
        self.unlock_dir = self.root / "runtime"
        self.unlock_dir.mkdir(mode=0o700)
        self.output = self.unlock_dir / "unsealed"
        self.parser = argparse.ArgumentParser()
        tpm.add_command(self.parser.add_subparsers(required=True))
        self.backup_master = MASTER
        self.tpm_master = MASTER
        self.fail_tpm = False
        patch = mock.patch.object(subprocess, "run", side_effect=self.run_child)
        self.child = patch.start()
        self.addCleanup(patch.stop)

    def run_child(self, args, **kwargs):
        self.assertNotIn(MASTER.decode().strip(), " ".join(args))
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        data = kwargs.get("input")
        if args == ["age-plugin-tpm", "--generate", "-o", "-"]:
            output = SEALED_ID
        elif args == ["age-plugin-tpm", "--convert"]:
            self.assertEqual(data, SEALED_ID)
            output = TPM_RECIPIENT.encode() + b"\n"
        elif args == ["age", "-r", TPM_RECIPIENT]:
            self.assertEqual(data, MASTER)
            output = CIPHERTEXT
        elif args == ["age", "-d"]:
            self.assertEqual(data, BACKUP)
            output = self.backup_master
        elif args[:3] == ["age", "-d", "-i"]:
            fd, = kwargs["pass_fds"]
            self.assertEqual(args[3:], [f"/proc/self/fd/{fd}"])
            self.assertEqual(os.pread(fd, len(SEALED_ID) + 1, 0), SEALED_ID)
            self.assertIn(data, (CIPHERTEXT, PREVIOUS))
            if self.fail_tpm:
                return subprocess.CompletedProcess(args, 1, MASTER)
            output = self.tpm_master
        elif args == ["age-keygen", "-y"]:
            output = {
                MASTER: RECIPIENT.encode() + b"\n",
                OTHER: b"age1wrongkey\n",
                MASTER + OTHER: RECIPIENT.encode() + b"\nage1wrongkey\n",
            }[data]
        else:
            self.fail(f"Unexpected child command: {args!r}")
        return subprocess.CompletedProcess(args, 0, output)

    def invoke(self, command, *args, directory=None):
        if directory is None:
            directory = self.enrollment
        ns = self.parser.parse_args([
            "tpm", command, "--tpm-dir", str(directory),
            "--expected-recipient", RECIPIENT, *args,
        ])
        ns.handler(ns)

    def enroll(self, *args, backup=None, directory=None):
        self.invoke("enroll", "--backup", str(self.backup if backup is None else backup),
                    *args, directory=directory)

    def install_previous(self):
        self.enrollment.mkdir()
        (self.enrollment / "tpm-identity.txt").write_bytes(SEALED_ID)
        (self.enrollment / "master-key.age").write_bytes(PREVIOUS)

    def assert_pair(self, ciphertext):
        actual = {p.name: p.read_bytes() for p in self.enrollment.iterdir()}
        self.assertEqual(actual, {"tpm-identity.txt": SEALED_ID, "master-key.age": ciphertext})

    def test_enrollment_and_verification_with_private_outputs(self):
        self.enroll()
        self.assert_pair(CIPHERTEXT)
        for p in self.enrollment.iterdir():
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        self.invoke("verify")
        tpm.unlock(self.enrollment, self.output)
        self.assertEqual(self.output.read_bytes(), MASTER)
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o600)
        self.assertEqual(self.backup.read_bytes(), BACKUP)

    def test_wrong_or_extra_backup_key_never_installs_a_pair(self):
        for payload in (OTHER, MASTER + OTHER):
            with self.subTest(payload=payload):
                self.backup_master = payload
                with self.assertRaises(tpm.TpmError):
                    self.enroll()
                self.assertFalse(self.enrollment.exists())
        self.assertNotIn(["age-plugin-tpm", "--generate", "-o", "-"],
                         [call.args[0] for call in self.child.call_args_list])

    def test_replacement_uses_same_identity_and_tests_ciphertext_before_commit(self):
        self.install_previous()
        identity = self.enrollment / "tpm-identity.txt"
        inode = identity.stat().st_ino
        with self.assertRaises(tpm.TpmError):
            self.enroll()
        self.assert_pair(PREVIOUS)
        self.fail_tpm = True
        with self.assertRaises(tpm.TpmError):
            self.enroll("--replace")
        self.assert_pair(PREVIOUS)
        self.fail_tpm = False
        self.enroll("--replace")
        self.assert_pair(CIPHERTEXT)
        self.assertEqual(identity.stat().st_ino, inode)
        self.assertNotIn(["age-plugin-tpm", "--generate", "-o", "-"],
                         [call.args[0] for call in self.child.call_args_list])

    def test_interruption_after_first_install_link_rolls_back(self):
        self.enrollment.mkdir()
        sentinel = self.enrollment / "unrelated"
        sentinel.write_bytes(b"leave in place")
        link = os.link

        def interrupted_link(*args, **kwargs):
            link(*args, **kwargs)
            raise KeyboardInterrupt

        with mock.patch.object(os, "link", side_effect=interrupted_link):
            with self.assertRaises(KeyboardInterrupt):
                self.enroll()
        self.assertEqual(list(self.enrollment.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_bytes(), b"leave in place")

    def test_failure_on_second_install_link_does_not_leave_the_first(self):
        link = os.link

        def fail_second(src, dest, **kwargs):
            if dest == "master-key.age":
                raise OSError("simulated link failure")
            link(src, dest, **kwargs)

        with mock.patch.object(os, "link", side_effect=fail_second):
            with self.assertRaises(OSError):
                self.enroll()
        self.assertFalse(self.enrollment.exists())
        self.assertEqual(self.backup.read_bytes(), BACKUP)

    def test_concurrent_reader_does_not_use_state_during_installation(self):
        self.install_previous()
        fd = os.open(self.enrollment, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.assertRaises(tpm.TpmError):
                self.invoke("verify")
            self.child.assert_not_called()
        finally:
            os.close(fd)
        self.invoke("verify")

    def test_incomplete_or_wrong_enrollment_does_not_verify(self):
        self.enrollment.mkdir()
        (self.enrollment / "master-key.age").write_bytes(CIPHERTEXT)
        for action in (lambda: self.invoke("verify"), lambda: self.enroll("--replace"),
                       lambda: tpm.unlock(self.enrollment, self.output)):
            with self.assertRaises(tpm.TpmError):
                action()
        self.assertFalse(self.output.exists())
        self.child.assert_not_called()
        (self.enrollment / "tpm-identity.txt").write_bytes(SEALED_ID)
        self.tpm_master = OTHER
        with self.assertRaises(tpm.TpmError):
            self.invoke("verify")

    def test_non_tpm_identity_is_rejected_before_decryption(self):
        self.install_previous()
        (self.enrollment / "tpm-identity.txt").write_bytes(SEALED_ID + b"AGE-PLUGIN-OTHER-1ABC\n")
        with self.assertRaises(tpm.TpmError):
            tpm.unlock(self.enrollment, self.output)
        self.assertFalse(self.output.exists())
        self.child.assert_not_called()

    def test_refuses_parent_state_backup_and_output_symlinks(self):
        self.install_previous()
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises((OSError, tpm.TpmError)):
            self.invoke("verify", directory=alias / self.enrollment.name)
        alias.unlink()
        alias.symlink_to(self.backup)
        with self.assertRaises((OSError, tpm.TpmError)):
            self.enroll("--replace", backup=alias)
        with self.assertRaises(tpm.TpmError):
            self.enroll("--replace", backup=self.enrollment / "master-key.age")
        self.output.symlink_to(self.backup)
        with self.assertRaises((OSError, tpm.TpmError)):
            tpm.unlock(self.enrollment, self.output)
        self.assertTrue(self.output.is_symlink())
        identity = self.enrollment / "tpm-identity.txt"
        identity.rename(self.root / "outside-identity")
        identity.symlink_to(self.root / "outside-identity")
        with self.assertRaises((OSError, tpm.TpmError)):
            self.invoke("verify")
        self.assertEqual(self.backup.read_bytes(), BACKUP)
        self.child.assert_not_called()

    def test_unlock_does_not_leave_output_from_failed_child_or_overwrite(self):
        self.install_previous()
        self.fail_tpm = True
        with self.assertRaises(tpm.TpmError) as failure:
            tpm.unlock(self.enrollment, self.output)
        self.assertNotIn(MASTER.decode().strip(), str(failure.exception))
        self.assertFalse(self.output.exists())
        self.fail_tpm = False
        self.output.write_bytes(b"previous caller key")
        with self.assertRaises((OSError, tpm.TpmError)):
            tpm.unlock(self.enrollment, self.output)
        self.assertEqual(self.output.read_bytes(), b"previous caller key")
        self.output.unlink()
        self.unlock_dir.chmod(0o755)
        with self.assertRaises(tpm.TpmError):
            tpm.unlock(self.enrollment, self.output)
        self.assertFalse(self.output.exists())

    def test_unlock_removes_a_partially_written_identity_on_cancellation(self):
        self.install_previous()
        fdopen = os.fdopen

        class Cancelled(BaseException):
            pass

        class InterruptingWriter:
            def __init__(self, fd):
                self.file = fdopen(fd, "wb")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.file.close()

            def write(self, data):
                self.file.write(data[:len(data) // 2])
                raise Cancelled

        with mock.patch.object(os, "fdopen", side_effect=lambda fd, mode: (
            InterruptingWriter(fd) if mode == "wb" else fdopen(fd, mode)
        )):
            with self.assertRaises(Cancelled):
                tpm.unlock(self.enrollment, self.output)
        self.assertFalse(self.output.exists())


@unittest.skipUnless(shutil.which("age-keygen"), "age-keygen not available")
class MasterIdentityTests(unittest.TestCase):
    def test_native_key_recipient_is_derived_not_read_from_comment(self):
        key_a = subprocess.check_output(["age-keygen"], stderr=subprocess.DEVNULL)
        key_b = subprocess.check_output(["age-keygen"], stderr=subprocess.DEVNULL)
        expected = subprocess.check_output(["age-keygen", "-y"], input=key_a).decode().strip()
        tpm._check_master(key_a, expected)
        with self.assertRaises(tpm.TpmError):
            tpm._check_master(f"# public key: {expected}\n".encode() + key_b, expected)

    @unittest.skipUnless(shutil.which("age") and hasattr(os, "memfd_create"), "Linux and age required")
    def test_real_age_reads_inherited_identity_fd_and_ciphertext_stdin(self):
        # Use a software recipient here: this checks the real age subprocess
        # interface without any TPM or credentials from the environment.
        key = subprocess.check_output(["age-keygen"], stderr=subprocess.DEVNULL)
        recipient = subprocess.check_output(["age-keygen", "-y"], input=key).decode().strip()
        ciphertext = subprocess.check_output(["age", "-r", recipient], input=MASTER)
        self.assertEqual(tpm._unseal(key, ciphertext), MASTER)


if __name__ == "__main__":
    unittest.main()
