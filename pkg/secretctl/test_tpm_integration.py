import errno
import hashlib
import json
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
            env = os.environ | {"HOME": str(scratch), "PATH": f"{scratch}:{os.environ['PATH']}"}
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

            previous_entries = set(scratch.iterdir())
            run_with_fixture_passphrase([*cli, "enroll", "--backup", str(backup), "--expected-recipient", public], env)
            default_enrollment, = set(scratch.iterdir()) - previous_entries
            self.check_default_secret_operations(scratch, key, public, env, default_enrollment)

    def check_default_secret_operations(self, scratch, key, public, env, default_enrollment):
        checkout = scratch / "checkout"
        checkout.mkdir()
        source = checkout / "item.age"
        encrypted = subprocess.check_output(["age", "-r", public], input=b"fixture payload", env=env)
        source.write_bytes(encrypted)
        metadata = checkout / "flake.nix"
        policy = {"secretctlPolicy.sourceRecipients": {"item.age": [public]}}
        metadata.write_text(json.dumps(policy))
        nix = scratch / "nix"
        nix.write_text(f"#!{sys.executable}\n" + '''import json, sys
from pathlib import Path
print(json.dumps(json.loads(Path("flake.nix").read_text())[sys.argv[3].removeprefix(".#")]))
''')
        nix.chmod(0o700)
        editor = scratch / "editor"
        editor.write_text('#!/bin/sh\nprintf updated > "$1"\n')
        editor.chmod(0o700)
        env = env | {"VISUAL": str(editor)}
        command = [sys.executable, str(SCRIPT), "--flake-dir", str(checkout)]
        result = subprocess.run([*command, "edit", "item.age"], env=env, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertIn(os.fsencode(default_enrollment), result.stderr)
        self.assertIn(hashlib.sha256(public.encode()).hexdigest().encode(), result.stderr)
        self.assertNotIn(key.read_bytes().splitlines()[-1], result.stdout + result.stderr)
        self.assertEqual(subprocess.check_output(["age", "-d", "-i", key, source], env=env), b"updated")

        destination = "a" * 32 + "-item.age"
        policy['secretctlTargets.host."fixture"'] = {
            "hostPubkey": public,
            "masterRecipients": [public],
            "storageDir": "deploy",
            "files": [{"source": "item.age", "sourceDigest": hashlib.sha256(source.read_bytes()).hexdigest(),
                       "destination": destination}],
        }
        metadata.write_text(json.dumps(policy))
        result = subprocess.run([*command, "rekey", "host", "fixture"], env=env, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(
            subprocess.check_output(["age", "-d", "-i", key, checkout / "deploy" / destination], env=env),
            b"updated",
        )

        before = source.read_bytes()
        result = subprocess.run([*command, "edit", "item.age", "--tpm-dir", str(scratch / "missing")],
                                env=env, capture_output=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(source.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
