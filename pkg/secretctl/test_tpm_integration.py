import errno
import os
from pathlib import Path
import pty
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

import tpm


SCRIPT = Path(__file__).with_name("secretctl.py")


def run_with_fixture_passphrase(args, env):
    pid, tty = pty.fork()
    if pid == 0:
        os.execvpe(args[0], args, env)
    transcript = bytearray()
    cursor = 0
    deadline = time.monotonic() + 15
    status = None
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([tty], [], [], remaining)[0]:
                raise TimeoutError("age did not complete its passphrase exchange")
            try:
                chunk = os.read(tty, 4096)
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                break  # Linux PTY EOF after the child exits.
            if not chunk:
                break
            transcript.extend(chunk)
            for marker in (b"passphrase", b"password"):
                offset = transcript.lower().find(marker, cursor)
                if offset != -1:
                    cursor = offset + len(marker)
                    os.write(tty, b"disposable fixture passphrase\n")
                    break
        _, status = os.waitpid(pid, 0)
        if status != 0:
            raise AssertionError(f"fixture command exited {status}: {transcript.decode(errors='replace')}")
    finally:
        os.close(tty)
        if status is None:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(pid, 0)


@unittest.skipUnless(sys.platform == "linux" and shutil.which("age-plugin-tpm"), "Linux and pinned TPM plugin required")
class RealSimulatorTests(unittest.TestCase):
    def test_enroll_verify_unlock_against_pinned_age_and_plugin(self):
        plugin = shlex.quote(shutil.which("age-plugin-tpm"))
        with tempfile.TemporaryDirectory() as work:
            scratch = Path(work).resolve()
            wrapper = scratch / "age-plugin-tpm"
            wrapper.write_text(f"#!/bin/sh\nexport _AGE_TPM_SIMULATOR=1\nexec {plugin} \"$@\"\n")
            wrapper.chmod(0o700)
            env = os.environ | {"PATH": f"{scratch}:{os.environ['PATH']}"}
            key = scratch / "source"
            backup = scratch / "backup.age"
            state = scratch / "enrollment"
            subprocess.run(["age-keygen", "-o", key], check=True, stderr=subprocess.DEVNULL)
            public = subprocess.check_output(["age-keygen", "-y", key], text=True).strip()
            run_with_fixture_passphrase(["age", "-p", "-o", str(backup), str(key)], env)
            original = backup.read_bytes()
            cli = [sys.executable, str(SCRIPT), "tpm"]
            options = ["--tpm-dir", str(state), "--expected-recipient", public]
            run_with_fixture_passphrase([*cli, "enroll", "--backup", str(backup), *options], env)
            subprocess.run([*cli, "verify", *options], env=env, check=True, timeout=10)
            runtime = scratch / "runtime"
            runtime.mkdir(mode=0o700)
            output = runtime / "identity"
            subprocess.run([sys.executable, "-c", "import tpm,sys; from pathlib import Path; tpm.unlock(Path(sys.argv[1]), Path(sys.argv[2]))",
                            str(state), str(output)], cwd=SCRIPT.parent, env=env, check=True, timeout=10)
            self.assertEqual(output.read_bytes(), key.read_bytes())
            self.assertEqual(backup.read_bytes(), original)
            failure = subprocess.run([*cli, "verify", *options], env=env | {"_AGE_TPM_SIMULATOR": "1"},
                                     capture_output=True, text=True, timeout=10)
            self.assertNotEqual(failure.returncode, 0)
            self.assertIn("test simulator", failure.stderr)


if __name__ == "__main__":
    unittest.main()
