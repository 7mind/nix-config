import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from flurry.cli import main, parser, time_report
from flurry.process import Timing


class CliTests(unittest.TestCase):
    def test_exclusions_before_and_after_command_are_additive(self):
        args = parser().parse_args(["--exclude", "one", "sync", "--exclude", "two", "--preserve"])
        self.assertEqual(args.global_excludes + args.exclude, ["one", "two"])
        self.assertTrue(args.preserve)

    def test_without_committing_alias_preserves_existing_edits(self):
        args = parser().parse_args(["sync", "--without-committing"])
        self.assertTrue(args.preserve)
        self.assertIsNone(args.commit)

    def test_update_input_is_repeatable_on_sync_and_plan(self):
        for command in ("sync", "plan"):
            with self.subTest(command=command):
                args = parser().parse_args([command, "--update-input", "nixpkgs", "--update-input", "home-manager"])
                self.assertEqual(args.update_input, ["nixpkgs", "home-manager"])

    def test_time_report_lists_slow_commands_as_pasteable_lines(self):
        class Slow:
            def slowest(self, limit, at_least):
                return (Timing(30.52, ("git", "-C", "/work/a b", "push", "--", "https://token@forge.example/x"), None),
                        Timing(8.2, ("nix", "flake", "update", "--refresh", "a"), Path("/work/.flurry/trial-1")))

        class Quick:
            def slowest(self, limit, at_least):
                return ()

        self.assertEqual(time_report(Slow(), 94.84).split("\n"), [
            "Time: 94.8 s. Slowest commands:",
            "    30.5 s  git -C '/work/a b' push -- 'https://[redacted]@forge.example/x'",
            "     8.2 s  cd /work/.flurry/trial-1 && nix flake update --refresh a",
        ])
        self.assertEqual(time_report(Quick(), 3.84), "Time: 3.8 s.")

    def test_help_needs_no_git_nix_or_authentication(self):
        with tempfile.TemporaryDirectory() as temporary:
            result = subprocess.run([sys.executable, "-m", "flurry", "--help"],
                                    env=os.environ | {"PATH": temporary}, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("pull", result.stdout)
            self.assertIn("resume", result.stdout)
            self.assertEqual(list(Path(temporary).iterdir()), [])

    def test_empty_workspace_status_and_graph_do_not_create_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for command in ("status", "graph"):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    status = main([command, "--root", temporary, "--json"])
                self.assertEqual(status, 0)
                json.loads(output.getvalue())
                self.assertFalse((root / ".flurry").exists())

    def test_verbose_traces_commands_to_stderr_without_changing_json(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            repo = root / "test workspace"
            (root / "flurry.toml").write_text('[repositories."test workspace"]\n')
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=Flurry Test", "-c", "user.email=test@example.invalid",
                            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
                            "commit", "-qm", "Initial commit", "--allow-empty"], check=True)
            previous_output = None
            for before, after in (([], []), (["--verbose"], []), ([], ["--verbose"])):
                with self.subTest(before=before, after=after):
                    output, errors = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                        status = main([*before, "status", "--root", temporary, "--json", "--color=always", *after])
                    self.assertEqual(status, 0, errors.getvalue())
                    self.assertEqual(len(json.loads(output.getvalue())["repositories"]), 1)
                    if previous_output is None:
                        previous_output = output.getvalue()
                        self.assertEqual(errors.getvalue(), "")
                    else:
                        self.assertEqual(output.getvalue(), previous_output)
                        self.assertIn(f"git -C '{repo}'", errors.getvalue())
                        self.assertRegex(errors.getvalue(), r"\[cmd \d+\] exit 0 in \d+\.\d{3}s")
                        self.assertNotIn("\x1b", errors.getvalue())

    def test_unknown_config_keys_fail_without_state_creation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "flurry.toml").write_text("version = 1\ntyop = true\n")
            errors = io.StringIO()
            with contextlib.redirect_stderr(errors):
                result = main(["status", "--root", temporary])
            self.assertEqual(result, 1)
            self.assertIn("Unknown configuration", errors.getvalue())
            self.assertFalse((root / ".flurry").exists())

    def test_error_output_shows_control_characters_as_escapes_and_keeps_its_lines(self):
        with tempfile.TemporaryDirectory() as temporary:
            (Path(temporary) / "flurry.toml").write_text('[repositories.dep]\nsource = "github:owner/repo\\u001b[2J"\n')
            errors = io.StringIO()
            with contextlib.redirect_stderr(errors):
                result = main(["status", "--root", temporary])
        self.assertEqual(result, 1)
        self.assertNotIn("\x1b", errors.getvalue())
        self.assertIn("source github:owner/repo\\x1b[2J: ", errors.getvalue())
        self.assertTrue(errors.getvalue().endswith("\n"))

    def test_nonpositive_timeout_is_rejected(self):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            result = main(["status", "--timeout", "0"])
        self.assertEqual(result, 1)
        self.assertIn("positive", errors.getvalue())
