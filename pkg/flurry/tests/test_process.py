import os
import re
import shlex
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from flurry.process import FlurryError, Runner, error_context, redact, reproduction


class ProcessTests(unittest.TestCase):
    def test_redacts_url_credentials_including_token_only_userinfo(self):
        self.assertEqual(redact("https://secret@forge.example/x"), "https://[redacted]@forge.example/x")
        self.assertEqual(redact("https://user:secret@forge.example/x"), "https://[redacted]@forge.example/x")

    def test_redacts_the_password_of_any_other_url_and_keeps_its_user(self):
        for url, shown in (("ssh://git:secret@forge.example/x", "ssh://git:[redacted]@forge.example/x"),
                           ("git+ssh://git:secret@forge.example:22/x", "git+ssh://git:[redacted]@forge.example:22/x"),
                           ("source tarball+https://user:secret@forge.example/x.tar.gz: refused", "source tarball+https://[redacted]@forge.example/x.tar.gz: refused"),
                           ("ftp://user:secret@forge.example/x and ssh://git@forge.example/y", "ftp://user:[redacted]@forge.example/x and ssh://git@forge.example/y"),
                           ("git@forge.example:team/x.git at 12:30", "git@forge.example:team/x.git at 12:30")):
            with self.subTest(url=url):
                self.assertEqual(redact(url), shown)

    def test_command_with_a_control_character_is_not_offered_for_pasting(self):
        self.assertEqual(reproduction(["git", "-C", "/work/a b", "status"], None), "  command: git -C '/work/a b' status")
        self.assertEqual(reproduction(["git", "-C", "/work/new\nline", "status"], None),
                         "  command (control characters shown as escapes): git -C '/work/new\\nline' status")
        self.assertEqual(reproduction(["git", "status"], Path("/work/\x1b[0m")),
                         "  command (control characters shown as escapes): cd '/work/\\x1b[0m' && git status")

    def test_background_commands_overlap_and_keep_their_order_status_and_output(self):
        runner = Runner(os.environ, 10)
        script = "import sys,time;time.sleep(0.4);print(sys.argv[1]);sys.stderr.write('note');sys.exit(int(sys.argv[2]))"
        commands = [[sys.executable, "-c", script, name, status] for name, status in (("first", "0"), ("second", "3"), ("third", "0"))]
        started = time.monotonic()
        with runner.background(commands, 3) as asked:
            results = asked.results()
        self.assertLess(time.monotonic() - started, 1.1)
        self.assertEqual([(result.stdout, result.stderr, result.returncode) for result in results],
                         [(b"first\n", b"note", 0), (b"second\n", b"note", 3), (b"third\n", b"note", 0)])
        self.assertEqual({timing.args[3] for timing in runner.slowest(5, 0.3)}, {"first", "second", "third"})

    def test_background_commands_start_no_more_than_the_limit_at_a_time(self):
        runner = Runner(os.environ, 10)
        with tempfile.TemporaryDirectory() as temporary:
            script = ("import os,sys,time;d=sys.argv[1];open(os.path.join(d,'s'+sys.argv[2]),'w').close();"
                      "print(len(os.listdir(d)));time.sleep(0.3);os.remove(os.path.join(d,'s'+sys.argv[2]))")
            with runner.background([[sys.executable, "-c", script, temporary, str(index)] for index in range(4)], 2) as asked:
                running = [int(result.stdout) for result in asked.results()]
        self.assertEqual(max(running), 2)

    def test_leaving_the_block_stops_background_commands_whatever_the_reason(self):
        for reason in (KeyboardInterrupt, FlurryError("abandoned")):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as temporary:
                marker = Path(temporary) / "pid"
                script = f"import os,time;open({str(marker)!r},'w').write(str(os.getpid()));time.sleep(30)"
                started = time.monotonic()
                with self.assertRaises(type(reason) if isinstance(reason, Exception) else reason):
                    with Runner(os.environ, 60).background([[sys.executable, "-c", script]] * 1, 4):
                        while not marker.exists() or not marker.read_text():
                            time.sleep(0.01)
                        raise reason
                self.assertLess(time.monotonic() - started, 5)
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(marker.read_text()), 0)

    def test_background_timeout_and_launch_failure_stop_the_other_commands(self):
        with tempfile.TemporaryDirectory() as temporary:
            marker = Path(temporary) / "pid"
            sleeper = [sys.executable, "-c", f"import os,time;open({str(marker)!r},'w').write(str(os.getpid()));time.sleep(30)"]
            with self.assertRaisesRegex(FlurryError, r"timed out after 0\.5 seconds \(--timeout\).*\n  command: "):
                with Runner(os.environ, 0.5).background([sleeper], 1) as asked:
                    asked.results()
            with self.assertRaises(ProcessLookupError):
                os.kill(int(marker.read_text()), 0)
            marker.unlink()
            missing = str(Path(temporary) / "missing-program")
            with self.assertRaisesRegex(FlurryError, rf"^Cannot execute {re.escape(missing)}: "):
                with Runner(os.environ, 60).background([sleeper, [missing]], 2):
                    self.fail("the block must not run")
            deadline = time.monotonic() + 5
            while marker.exists() and marker.read_text() and time.monotonic() < deadline:
                try:
                    os.kill(int(marker.read_text()), 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                self.assertFalse(marker.exists() and marker.read_text(), "a started command outlived the failed launch of its sibling")

    def test_arguments_are_not_shell_evaluated(self):
        runner = Runner(os.environ, 10)
        result = runner.text([sys.executable, "-c", "import sys;print(sys.argv[1])", "$(exit 7)"], None)
        self.assertEqual(result, "$(exit 7)")

    def test_failed_command_is_an_error_and_credentials_are_redacted(self):
        runner = Runner(os.environ, 10)
        with self.assertRaises(FlurryError) as error:
            runner.run([sys.executable, "-c", "import sys;sys.stderr.write('https://token@forge.example/x');sys.exit(3)"], None)
        self.assertNotIn("token@", str(error.exception))
        self.assertIn("(3)", str(error.exception))

    def test_failure_names_the_program_status_output_and_a_pasteable_command(self):
        with tempfile.TemporaryDirectory(prefix="flurry process ") as temporary:
            args = [sys.executable, "-c", "import sys;sys.stderr.write('refused\\n');sys.exit(4)",
                    "an argument", "https://token@forge.example/x"]
            with self.assertRaises(FlurryError) as raised:
                Runner(os.environ, 10).call(args, Path(temporary), None, {}, True)
            first, command = str(raised.exception).split("\n")
            self.assertEqual(first, f"{sys.executable} failed (4): refused")
            self.assertEqual(shlex.split(command.removeprefix("  command: ")),
                             ["cd", temporary, "&&", *args[:-1], "https://[redacted]@forge.example/x"])

    def test_silent_failure_and_launch_failure_still_name_the_command(self):
        runner = Runner(os.environ, 10)
        with self.assertRaisesRegex(FlurryError, r"failed \(2\): no output\n  command: .* -c 'import sys;sys\.exit\(2\)'$"):
            runner.run([sys.executable, "-c", "import sys;sys.exit(2)"], None)
        with tempfile.TemporaryDirectory() as temporary:
            missing = str(Path(temporary) / "missing-program")
            with self.assertRaisesRegex(FlurryError, rf"^Cannot execute {re.escape(missing)}: .*\n  command: {re.escape(missing)} --flag$"):
                runner.run([missing, "--flag"], None)

    def test_git_status_answers_only_with_allowed_statuses(self):
        runner = Runner(os.environ, 10)
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            runner.run(["git", "init", "-q", str(repo)], None)
            self.assertEqual(runner.git_status(repo, "symbolic-ref", "--quiet", "HEAD", allowed=(0, 1)), 0)
            self.assertEqual(runner.git_status(repo, "show-ref", "--verify", "--quiet", "refs/heads/absent", allowed=(0, 1)), 1)
            with self.assertRaisesRegex(FlurryError, r"^git failed \(128\): .*\n  command: git -C \S+ .* merge-base --is-ancestor absent HEAD$"):
                runner.git_status(repo, "merge-base", "--is-ancestor", "absent", "HEAD", allowed=(0, 1))

    def test_error_context_names_each_subject_once_and_only_for_flurry_errors(self):
        with self.assertRaises(FlurryError) as raised:
            with error_context("paddock"), error_context("paddock"), error_context("updating flake.lock"):
                raise FlurryError("nix failed (1): evaluation error")
        self.assertEqual(str(raised.exception), "paddock: updating flake.lock: nix failed (1): evaluation error")
        with self.assertRaises(KeyError) as other:
            with error_context("paddock"):
                raise KeyError("missing")
        self.assertEqual(other.exception.args, ("missing",))

    def test_slowest_commands_are_kept_longest_first_above_a_threshold(self):
        runner = Runner(os.environ, 10)
        clock = iter([0.0, 2.5, 10.0, 10.2, 20.0, 27.0])
        with tempfile.TemporaryDirectory() as temporary, patch("flurry.process.monotonic", lambda: next(clock)):
            runner.run([sys.executable, "-c", "pass", "first"], Path(temporary))
            runner.run([sys.executable, "-c", "pass", "quick"], None)
            with self.assertRaises(FlurryError):
                runner.run([sys.executable, "-c", "import sys;sys.exit(1)", "failed"], None)
            self.assertEqual([(timing.args[-1], timing.seconds, timing.cwd) for timing in runner.slowest(5, 1.0)],
                             [("failed", 7.0, None), ("first", 2.5, Path(temporary))])
            self.assertEqual([timing.args[-1] for timing in runner.slowest(1, 0.0)], ["failed"])

    def test_command_trace_preserves_results_and_redacts_credentials(self):
        lines = []
        runner = Runner(os.environ, 10, trace=lines.append)
        url = "HtTpS://user:token@forge.example/name"
        args = [sys.executable, "-c", "import sys;print(sys.argv[1]);sys.exit(3)", url, "space and\nnewline\x1b"]
        result = runner.call(args, Path.cwd(), None, {"PRIVATE": "not logged"}, False)
        self.assertEqual((result.returncode, result.stdout), (3, f"{url}\n".encode()))
        self.assertEqual(len(lines), 2)
        self.assertIn("[cmd 1] start: cd ", lines[0])
        self.assertIn("HtTpS://[redacted]@forge.example/name", lines[0])
        self.assertIn("space and\\nnewline\\x1b", lines[0])
        for private in ("user:token", "not logged", "\n", "\x1b"):
            self.assertNotIn(private, lines[0])
        self.assertRegex(lines[1], r"^\[cmd 1\] exit 3 in \d+\.\d{3}s$")

    def test_command_trace_times_checked_errors_launch_failure_and_timeout(self):
        lines = []
        runner = Runner(os.environ, 0.05, trace=lines.append)
        with tempfile.TemporaryDirectory() as temporary:
            for args, match, outcome in (
                (["git", "--not-a-flurry-test-option"], "failed", r"exit [1-9]\d*"),
                ([str(Path(temporary) / "missing-program")], "Cannot execute", "launch failed"),
                ([sys.executable, "-c", "import time;time.sleep(5)"], "timed out", "timed out"),
            ):
                with self.subTest(match=match):
                    with self.assertRaisesRegex(FlurryError, match):
                        runner.run(args, None)
                    self.assertIn("start:", lines[-2])
                    self.assertRegex(lines[-1], rf"{outcome} in \d+\.\d{{3}}s$")

    def test_concurrent_command_trace_pairs_start_and_finish_by_id(self):
        lines = []
        runner = Runner(os.environ, 10, trace=lines.append)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: runner.run(["git", "--version"], None), range(8)))
        starts = [re.match(r"^\[cmd (\d+)\] start:", line)[1] for line in lines if "start:" in line]
        finishes = [re.match(r"^\[cmd (\d+)\] exit 0 in", line)[1] for line in lines if "exit 0 in" in line]
        self.assertEqual(len(set(starts)), 8)
        self.assertCountEqual(starts, finishes)
        for command_id in starts:
            positions = [i for i, line in enumerate(lines) if line.startswith(f"[cmd {command_id}] ")]
            self.assertEqual(len(positions), 2)
            self.assertIn("start:", lines[positions[0]])

    def test_ambient_git_routing_cannot_redirect_workspace_operations(self):
        with self.assertRaisesRegex(FlurryError, "GIT_DIR"):
            Runner(os.environ | {"GIT_DIR": "/unrelated/repository"}, 10)

    def test_timeout_stops_descendants_before_they_can_write(self):
        with tempfile.TemporaryDirectory() as temporary:
            marker = Path(temporary) / "late-write"
            child = f"import time;from pathlib import Path;time.sleep(0.2);Path({str(marker)!r}).write_text('late')"
            parent = f"import subprocess,sys,time;subprocess.Popen([sys.executable,'-c',{child!r}]);time.sleep(5)"
            with self.assertRaises(FlurryError):
                Runner(os.environ, 0.05).run([sys.executable, "-c", parent], None)
            time.sleep(0.3)
            self.assertFalse(marker.exists(), "Timed-out command left a mutating descendant running")

    def test_timeout_is_not_success(self):
        runner = Runner(os.environ, 0.01)
        with self.assertRaisesRegex(FlurryError, "timed out"):
            runner.run([sys.executable, "-c", "import time;time.sleep(5)"], None)
