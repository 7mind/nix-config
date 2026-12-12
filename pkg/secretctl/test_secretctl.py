import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("secretctl.py")


def command(*args, **kwargs):
    return subprocess.run(args, capture_output=True, check=True, **kwargs).stdout


class SecretctlTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "fixture"
        self.root.mkdir()
        self.env = os.environ | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                                 "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                                 "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid"}
        executables = self.base / "bin"
        executables.mkdir()
        self.env["PATH"] = str(executables) + os.pathsep + self.env["PATH"]
        self.env["FIXTURE_METADATA"] = str(self.root / "flake.nix")
        nix = executables / "nix"
        nix.write_text(f"#!{sys.executable}\n" + '''import json, os, sys
from pathlib import Path
assert sys.argv[1:3] == ["eval", "--json"]
attr = sys.argv[3].removeprefix(".#")
audit_flags = ["--option", "allow-import-from-derivation", "false"] if attr.startswith("secretctlAudit.") else []
assert sys.argv[4:] == ["--no-write-lock-file", "--offline", *audit_flags], sys.argv
fixture = Path(os.environ["FIXTURE_METADATA"])
assert Path.cwd() == fixture.parent
print(json.dumps(json.loads(fixture.read_text())[attr]))
''')
        nix.chmod(0o700)
        self.master, self.master_recipient = self.key("master")
        self.other, self.other_recipient = self.key("other")
        self.host = self.base / "host"
        command("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.host))
        self.host_recipient = " ".join(self.host.with_suffix(".pub").read_text().split()[:2])
        self.source = self.root / "secrets/master/item.age"
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(self.encrypt(b"fixture payload\n", self.master_recipient))
        self.host_manifest, self.out = self.manifest("deploy/host", self.source, self.host_recipient, self.master_recipient)
        self.home_manifest, self.home_out = self.manifest("deploy/native", self.source, self.other_recipient, self.master_recipient)
        self.metadata = {
            'secretctlTargets.host."fixture"': self.host_manifest,
            'secretctlTargets.home."master@fixture-x86_64"': self.home_manifest,
            'secretctlTargets.user."fixture"."master"': self.manifest("deploy/user", self.source, self.host_recipient, self.master_recipient)[0],
            "secretctlPolicy.sourceRecipients": {"secrets/master": [self.master_recipient]},
        }
        self.save_metadata()
        self.git("init", "-q")
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")

    def save_metadata(self):
        (self.root / "flake.nix").write_text(json.dumps(self.metadata))

    def git(self, *args):
        return command("git", *args, cwd=self.root, env=self.env).decode()

    def key(self, name):
        path = self.base / name
        command("age-keygen", "-o", str(path))
        return path, command("age-keygen", "-y", str(path)).decode().strip()

    def encrypt(self, plaintext, *recipients):
        return command("age", "-e", *(arg for recipient in recipients for arg in ("-r", recipient)), input=plaintext)

    def decrypt(self, key, path):
        return command("age", "-d", "-i", str(key), str(path))

    def manifest(self, storage, source, target, master):
        source_digest = hashlib.sha256(source.read_bytes()).hexdigest()
        recipient_digest = hashlib.sha256(target.encode()).hexdigest()
        filename = hashlib.sha256((recipient_digest + source_digest).encode()).hexdigest()[:32] + "-" + source.name
        return ({"hostPubkey": target, "masterRecipients": [master], "storageDir": storage,
                 "files": [{"source": str(source.relative_to(self.root)), "sourceDigest": source_digest,
                            "destination": filename}]}, self.root / storage / filename)

    def invoke(self, *args, ok=True, env=None):
        result = subprocess.run([sys.executable, str(SCRIPT), "--flake-dir", str(self.root), "--offline", *map(str, args)],
                                cwd=self.base, env=self.env | (env or {}), capture_output=True, text=True, timeout=10)
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
        return result

    def audit_metadata(self, *, incomplete=False):
        def binding(name, source, kind):
            return {"name": name, "source": source, "kind": kind, "enabled": True,
                    "externalSource": False, "intermediary": False,
                    "user": "fixture-user", "target": "fixture",
                    "masters": [self.master_recipient], "recipient": self.host_recipient}

        self.metadata["secretctlAudit.targets"] = {"nixos": ["fixture", "unavailable"] if incomplete else ["fixture"],
                                                  "darwin": [], "home": ["fixture-home"]}
        self.metadata["secretctlAudit.sourceRecipients"] = self.metadata["secretctlPolicy.sourceRecipients"]
        self.metadata['secretctlAudit.nixos."fixture"'] = [
            binding("declared-token", "secrets/master/item.age", "host"),
            binding("policy-gap", "secrets/generic/unclassified.age", "host"),
        ]
        self.metadata['secretctlAudit.home."fixture-home"'] = [binding("runtime-token", None, "runtime-home")]
        self.save_metadata()

    def test_audit_shows_declared_access_and_policy_gaps_without_opening_secrets(self):
        self.audit_metadata()
        self.git("add", "flake.nix")
        extra = self.root / "orphan-ciphertext.age"
        extra.write_bytes(b"not a configured binding")
        self.git("add", extra.name)
        before = self.git("status", "--porcelain")
        identity_call = self.base / "credential-tool-called"
        for name in ("age", "age-keygen", "age-plugin-tpm"):
            tool = self.base / "bin" / name
            tool.write_text(f'#!/bin/sh\ntouch "{identity_call}"\nexit 99\n')
            tool.chmod(0o700)
        result = self.invoke("audit")
        rows = {name: next(line for line in result.stdout.splitlines() if name in line)
                for name in ("declared-token", "policy-gap", "runtime-token")}
        self.assertIn("secrets/master/item.age", rows["declared-token"])
        self.assertIn(hashlib.sha256(self.master_recipient.encode()).hexdigest()[:12], rows["declared-token"])
        self.assertIn("missing", rows["policy-gap"])
        self.assertIn("runtime-home", rows["runtime-token"])
        self.assertNotIn(self.master_recipient, result.stdout)
        self.assertNotIn(extra.name, result.stdout)
        self.assertFalse(identity_call.exists())
        self.assertEqual(self.git("status", "--porcelain"), before)

    def test_incomplete_audit_keeps_available_rows_but_returns_failure(self):
        self.audit_metadata(incomplete=True)
        result = self.invoke("audit", ok=False)
        self.assertIn("declared-token", result.stdout)
        self.assertIn("runtime-token", result.stdout)
        self.assertIn("unavailable", result.stderr)

    def test_plan_and_rekey_use_only_the_named_target_and_stage_opt_in(self):
        plan = self.invoke("plan", "rekey", "host", "fixture")
        self.assertIn(str(self.out.relative_to(self.root)), plan.stdout)
        self.assertFalse((self.root / "deploy").exists())
        self.invoke("rekey", "host", "fixture", "--identity", self.master, "--stage")
        self.assertEqual(self.decrypt(self.host, self.out), b"fixture payload\n")
        self.assertEqual(list((self.root / "deploy").glob("**/*.age")), [self.out])
        self.assertEqual(self.git("diff", "--cached", "--name-only").splitlines(), [str(self.out.relative_to(self.root))])
        self.assertNotEqual(subprocess.run(["age", "-d", "-i", self.other, self.out], capture_output=True).returncode, 0)
        self.invoke("rekey", "home", "master@fixture-x86_64", "--identity", self.master)
        self.assertEqual(self.decrypt(self.other, self.home_out), b"fixture payload\n")
        self.assertEqual(self.git("diff", "--cached", "--name-only").splitlines(), [str(self.out.relative_to(self.root))])

    def test_wrong_identity_cannot_rekey_even_if_it_can_decrypt_the_source(self):
        self.source.write_bytes(self.encrypt(b"fixture payload", self.master_recipient, self.other_recipient))
        self.metadata['secretctlTargets.host."fixture"'], out = self.manifest("deploy/host", self.source, self.host_recipient, self.master_recipient)
        self.save_metadata()
        failure = self.invoke("rekey", "host", "fixture", "--identity", self.other, "--stage", ok=False)
        self.assertIn("not a declared master recipient", failure.stderr)
        self.assertFalse(out.exists())
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")

    def test_failed_second_source_does_not_publish_or_stage_first(self):
        wrong = self.source.with_name("wrong.age")
        wrong.write_bytes(self.encrypt(b"not for the master identity", self.other_recipient))
        extra, _ = self.manifest("deploy/host", wrong, self.host_recipient, self.master_recipient)
        self.host_manifest["files"].extend(extra["files"])
        self.save_metadata()
        self.invoke("rekey", "host", "fixture", "--identity", self.master, "--stage", ok=False)
        self.assertFalse((self.root / "deploy").exists())
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")

    def test_nix_digest_must_still_match_source(self):
        self.source.write_bytes(self.encrypt(b"changed", self.master_recipient))
        failure = self.invoke("rekey", "host", "fixture", "--identity", self.master, ok=False)
        self.assertIn("source changed", failure.stderr)
        self.assertFalse(self.out.exists())

    def test_symlink_cannot_redirect_rekey_outside_checkout(self):
        outside = self.base / "outside"
        outside.mkdir()
        (self.root / "deploy").symlink_to(outside, target_is_directory=True)
        self.invoke("rekey", "host", "fixture", "--identity", self.master, ok=False)
        self.assertEqual(list(outside.iterdir()), [])

    def test_edit_preserves_declared_access_and_failed_editor_leaves_source_alone(self):
        editor = self.base / "editor"
        editor.write_text("#!/bin/sh\nprintf updated > \"$1\"\nexit \"${EDITOR_EXIT:-0}\"\n")
        editor.chmod(0o700)
        env = {"VISUAL": str(editor)}
        relative = self.source.relative_to(self.root)
        initial = self.source.read_bytes()
        self.invoke("edit", relative, "--identity", self.master, env=env | {"EDITOR_EXIT": "8"}, ok=False)
        self.assertEqual(self.source.read_bytes(), initial)
        result = self.invoke("edit", relative, "--identity", self.master, env=env)
        self.assertIn(str(self.master), result.stderr)
        self.assertNotIn(self.master.read_text().splitlines()[-1], result.stdout + result.stderr)
        self.assertEqual(self.decrypt(self.master, self.source), b"updated")
        self.assertNotEqual(subprocess.run(["age", "-d", "-i", self.other, self.source], capture_output=True).returncode, 0)

    def test_recipients_set_uses_previous_identity_and_new_path_policy(self):
        relative = str(self.source.relative_to(self.root))
        self.metadata["secretctlPolicy.sourceRecipients"][relative] = [self.other_recipient]
        self.save_metadata()
        self.invoke("recipients", "set", relative, "--from-recipient", self.master_recipient, "--identity", self.master)
        self.assertEqual(self.decrypt(self.other, self.source), b"fixture payload\n")
        self.assertNotEqual(subprocess.run(["age", "-d", "-i", self.master, self.source], capture_output=True).returncode, 0)


if __name__ == "__main__":
    unittest.main()
