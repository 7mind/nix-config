"""Effectual-GoodCommunication: actual Git and Nix, temporary file-only remotes."""
import contextlib
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from flurry.cli import main
from flurry.git import Git
from flurry.nix import Nix
from flurry.process import FlurryError, Runner, remote_head
from flurry.state import Journal
from flurry.sync import Sync, SyncOptions, frozen_lock, plan_sync
from flurry.workspace import load_config


class FrozenBoundaryTests(unittest.TestCase):
    def test_equivalent_duplicate_lock_nodes_are_not_a_boundary_change(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = {"type": "github", "owner": "example", "repo": "frozen", "rev": "a" * 40}
            lock = root / "flake.lock"
            nodes = {"root": {"inputs": {"one": "one", "two": "two", "alias": ["two"]}},
                     "one": {"locked": source}, "two": {"locked": source}}
            lock.write_text(json.dumps({"root": "root", "nodes": nodes}))
            before = frozen_lock(root, {"github.com/example/frozen"})
            nodes["root"]["inputs"]["two"] = "one"
            del nodes["two"]
            lock.write_text(json.dumps({"root": "root", "nodes": nodes}))
            self.assertTrue(before.matches(frozen_lock(root, {"github.com/example/frozen"})))

    def test_existing_frozen_pin_may_gain_or_lose_an_alias(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            lock = root / "flake.lock"
            source = {"type": "github", "owner": "example", "repo": "frozen", "rev": "a" * 40}
            identities = {"github.com/example/frozen"}
            nodes = {"root": {"inputs": {"frozen": "pin"}}, "pin": {"locked": source}}
            lock.write_text(json.dumps({"root": "root", "nodes": nodes, "version": 7}))
            before = frozen_lock(root, identities)
            nodes["root"]["inputs"]["alias"] = ["frozen"]
            lock.write_text(json.dumps({"root": "root", "nodes": nodes, "version": 7}))
            after = frozen_lock(root, identities)
            self.assertTrue(before.matches(after))
            self.assertTrue(after.matches(before))


class SyncFixture:
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="flurry-sync-")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.root = self.directory / "workspace with spaces"
        self.root.mkdir()
        self.origins = self.directory / "origins"
        self.origins.mkdir()
        self.seeds = self.directory / "seeds"
        self.seeds.mkdir()
        home = self.directory / "home"
        home.mkdir()
        self.env = os.environ | {
            "HOME": str(home), "XDG_CACHE_HOME": str(home / ".cache"),
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            "GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0",
        }
        self.runner = Runner(self.env, 90)
        self.nix = Nix(self.runner)
        self.events = []
        self.sync = Sync(self.runner, self.nix, Git(self.runner), self.events.append)
        self.repos = {}

    def git(self, path, *args):
        return self.runner.git_text(path, *args)

    def add_repo(self, name, dependencies, *, flake=True, workspace=True):
        origin = self.origins / (name + ".git")
        seed = self.seeds / name
        self.runner.run(["git", "init", "--bare", "--initial-branch=main", str(origin)], None)
        self.runner.run(["git", "init", "--initial-branch=main", str(seed)], None)
        inputs = "\n".join(f'  inputs.{key}.url = "git+{self.origins.joinpath(provider + ".git").as_uri()}?ref=main";' for key, provider in dependencies.items())
        args = ", ".join(["self", *dependencies])
        if flake:
            (seed / "flake.nix").write_text("{\n" + inputs + f"\n  outputs = {{ {args} }}: {{ lib.answer = 1; }};\n}}\n")
        (seed / "edit.txt").write_text("base\n")
        self.git(seed, "add", ".")
        if dependencies:
            self.nix.update(seed, tuple(dependencies))
            self.git(seed, "add", "flake.lock")
        self.git(seed, "commit", "-m", "initial")
        self.git(seed, "remote", "add", "origin", origin.as_uri())
        self.git(seed, "push", "-u", "origin", "main")
        repo = self.root / name if workspace else seed
        if workspace:
            self.runner.run(["git", "clone", "--no-recurse-submodules", str(origin), str(repo)], None)
        self.repos[name] = (repo, origin, seed)
        return repo

    def options(self, mode):
        return SyncOptions(mode, None, None, "eval", ())

    def global_merge_rules(self):
        directory = self.directory / 'git-settings'
        directory.mkdir()
        rules = directory / 'immutable-attributes'
        rules.write_text('*.nix merge=mergiraf\n*.lock merge=mergiraf\n')
        attributes = directory / 'git/attributes'
        attributes.parent.mkdir()
        attributes.symlink_to(rules)
        self.runner.environment['XDG_CONFIG_HOME'] = str(directory)
        self.runner.environment['GIT_CONFIG_GLOBAL'] = str(directory / 'config')
        self.git(self.directory, 'config', '--global', 'merge.mergiraf.driver', 'false %O %A %B')
        return rules

    def user_stashes(self, repo):
        for iteration in range(2):
            tracked = repo / 'edit.txt'
            tracked.write_text(f'staged {iteration}\n')
            self.git(repo, 'add', 'edit.txt')
            tracked.write_text(f'working {iteration}\n')
            (repo / 'untracked').write_text(f'private {iteration}\n')
            self.git(repo, 'stash', 'push', '-u', '-m', f'user {iteration}')
        return self.git(repo, 'stash', 'list', '--format=%H')

    def run_sync(self, options):
        return self.sync.run(load_config(self.root, options.excludes), options, None)

    @contextlib.contextmanager
    def observed(self, after_command=lambda args: None):
        """Every command of a run in the order it ended; `after_command` runs right after each, in the thread that ran it."""
        commands = []
        call = self.runner.call

        def record(args, *rest):
            result = call(args, *rest)
            commands.append(list(args))
            after_command(args)
            return result

        with patch.object(self.runner, "call", side_effect=record):
            yield commands

    def remote_head(self, name):
        return self.git(self.repos[name][1], "rev-parse", "refs/heads/main")


class PushAdvertisementTests(unittest.TestCase):
    def test_remote_head_rejects_malformed_output_instead_of_treating_it_as_absent(self):
        ref = "refs/heads/main"
        record = b"a" * 40 + b"\trefs/heads/main\n"
        for output in (b"garbage\n", b"\n", record + b"garbage\n", record * 2, record.replace(b"\t", b" "),
                       b"b" * 41 + b"\trefs/heads/main\n", record.replace(b"main", b"unrelated")):
            with self.subTest(output=output), patch.object(Runner, "run", return_value=output):
                with self.assertRaisesRegex(FlurryError, "Malformed/ambiguous remote ref response"):
                    remote_head(Runner(os.environ, 10), Path("."), "file:///unused", ref)


@unittest.skipUnless(shutil.which("nix") and os.environ.get("FLURRY_REAL_NIX") != "0", "real-Nix leg explicitly disabled or Nix unavailable")
class DefaultBranchTests(SyncFixture, unittest.TestCase):
    """An input without a ref follows the default branch of the repository Git reads it from, asked before and after the rehearsals."""

    def follow_origin(self):
        a = self.add_repo("a", {})
        b = self.add_repo("b", {"a": "a"})
        declaration = b / "flake.nix"
        url = "git+" + self.origins.joinpath("a.git").as_uri()
        declaration.write_text(declaration.read_text().replace(url + "?ref=main", url))
        self.git(b, "add", "flake.nix")
        self.nix.update(b, ("a",))
        self.git(b, "add", "flake.lock")
        self.git(b, "commit", "-m", "Follow the provider's default branch")
        self.git(b, "push", "origin", "main")
        return a, b

    def test_default_branch_is_asked_of_the_input_before_and_after_the_rehearsals(self):
        a, b = self.follow_origin()
        self.git(a, "commit", "--allow-empty", "-m", "provider work")
        with self.observed() as commands:
            self.assertEqual(self.run_sync(self.options("preserve")).document["status"], "complete")
        self.assertEqual(self.nix.locked_inputs(b)["a"].rev, self.remote_head("a"))
        steps = ["default" if "--symref" in args else "clone" if "clone" in args else None for args in commands]
        self.assertEqual([step for step in steps if step], ["default", "clone", "clone", "default"])
        before, after = (args for args in commands if "--symref" in args)
        for args in (before, after):
            self.assertEqual(args[-3:], ["--symref", self.origins.joinpath("a.git").as_uri(), "HEAD"])
        # Each lookup runs where the provider's flake was read: the checkout first, its rehearsed copy afterwards.
        self.assertEqual(before[2], str(a))
        self.assertRegex(after[2], r"/\.flurry/runs/[0-9a-f]{32}/trial-0$")

    def test_default_branch_that_moves_during_the_rehearsals_is_refused_before_any_publication(self):
        a, _ = self.follow_origin()
        origin = self.repos["a"][1]
        self.git(origin, "branch", "other", "main")
        self.git(a, "commit", "--allow-empty", "-m", "provider work")
        published = self.remote_head("a")

        def move_after_a_baseline_fetch(args):
            if args[-1].endswith(":refs/flurry/baseline"):
                self.git(origin, "symbolic-ref", "HEAD", "refs/heads/other")

        with self.observed(after_command=move_after_a_baseline_fetch):
            with self.assertRaisesRegex(FlurryError, r"^b\.a tracks refs/heads/other, but a would push refs/heads/main to origin; "):
                self.run_sync(self.options("preserve"))
        self.assertEqual(self.remote_head("a"), published)

    def test_input_whose_url_git_rewrites_to_another_repository_follows_what_git_reads(self):
        a, _ = self.follow_origin()
        origin = self.repos["a"][1]
        self.git(origin, "branch", "topic", "main")
        self.git(a, "fetch", "origin")
        self.git(a, "switch", "-c", "topic", "--track", "origin/topic")
        mirror = self.origins / "read-mirror.git"
        self.runner.run(["git", "clone", "--bare", origin.as_uri(), str(mirror)], None)
        self.git(mirror, "symbolic-ref", "HEAD", "refs/heads/topic")
        self.runner.environment["GIT_CONFIG_GLOBAL"] = str(self.directory / "git-config")
        self.git(a, "config", "--global", f"url.{mirror.as_uri()}.insteadOf", origin.as_uri())
        self.assertEqual(self.run_sync(self.options("preserve")).document["status"], "complete")

    def test_provider_on_another_branch_is_refused_before_any_rehearsal(self):
        a, _ = self.follow_origin()
        self.git(a, "checkout", "-b", "topic")
        (self.root / "flurry.toml").write_text('[repositories.a]\nrebase_onto = "origin/main"\n')
        published = self.remote_head("a")
        with self.assertRaisesRegex(FlurryError, r"^b\.a tracks refs/heads/main, but a would push refs/heads/topic to origin; "):
            self.run_sync(self.options("preserve"))
        self.assertEqual(self.remote_head("a"), published)
        self.assertEqual(list((self.root / ".flurry" / "runs").glob("*/trial-*")), [])

    def test_remote_without_a_default_branch_asks_for_an_explicit_ref(self):
        self.follow_origin()
        origin = self.repos["a"][1]
        self.git(origin, "symbolic-ref", "HEAD", "refs/heads/absent")
        with self.assertRaises(FlurryError) as refusal:
            self.run_sync(self.options("preserve"))
        self.assertEqual(str(refusal.exception).splitlines()[0],
                         f"b.a: cannot resolve the default branch of {origin.as_uri()} (HEAD of {origin.as_uri()} names no branch); "
                         "declare an explicit ref for this input")


class LocalGitSyncTests(SyncFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.repo = self.add_repo("a", {}, flake=False)
        (self.root / "flurry.toml").write_text('[repositories.a]\n')
        self.preserve = SyncOptions("preserve", None, None, "none", ())

    def journal(self):
        return json.loads(next((self.root / ".flurry" / "runs").glob("*/run.json")).read_text())

    def test_success_removes_only_its_trial_clones_and_keeps_journal(self):
        self.add_repo("b", {}, flake=False)
        (self.root / "flurry.toml").write_text('[repositories.a]\n[repositories.b]\n')
        earlier = Journal(self.root, self.preserve.to_dict())
        earlier.finish("complete", "previous run")
        old_trial = earlier.directory / "trial-0"
        old_trial.mkdir()
        retained = old_trial / "edit.txt"
        retained.write_text("old trial\n")

        journal = self.run_sync(self.preserve)

        saved = json.loads(journal.path.read_text())
        self.assertEqual(saved["status"], "complete")
        self.assertEqual(set(saved["repositories"]), {"a", "b"})
        self.assertEqual(list(journal.directory.glob("trial-*")), [])
        self.assertEqual(retained.read_text(), "old trial\n")
        self.assertTrue(earlier.path.is_file())

    def test_excluded_unborn_checkout_does_not_block_plan_or_sync(self):
        scratch = self.root / "scratch-new"
        self.runner.run(["git", "init", "--initial-branch=main", str(scratch)], None)
        flake = scratch / "flake.nix"
        flake.write_text("{ outputs = _: {}; }\n")
        self.git(scratch, "add", "flake.nix")
        index = scratch / ".git/index"
        before = (flake.read_bytes(), index.read_bytes(), self.git(scratch, "symbolic-ref", "HEAD"))
        self.git(self.repo, "commit", "--allow-empty", "-m", "selected work")
        selected = self.git(self.repo, "rev-parse", "HEAD")
        options = SyncOptions("preserve", None, None, "none", ("scratch-*",))
        config = load_config(self.root, options.excludes)

        plan = plan_sync(config, self.runner, self.nix, options)
        self.assertEqual(plan.to_dict()["order"], ["a"])
        output = io.StringIO()
        with patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stdout(output):
            self.assertEqual(main(["status", "--root", str(self.root), "--exclude", "scratch-*", "--json"]), 0)
        row, = (row for row in json.loads(output.getvalue())["repositories"] if row["name"] == scratch.name)
        self.assertTrue(row["excluded"])
        self.assertIsNone(row["head"])
        journal = self.run_sync(options)
        self.assertEqual(set(journal.document["repositories"]), {"a"})
        self.assertEqual(self.remote_head("a"), selected)
        self.assertEqual((flake.read_bytes(), index.read_bytes(), self.git(scratch, "symbolic-ref", "HEAD")), before)
        self.assertEqual(self.git(scratch, "for-each-ref"), "")
        with self.assertRaisesRegex(FlurryError, "scratch-new:.*no commits"):
            plan_sync(load_config(self.root, ()), self.runner, self.nix, self.preserve)

    def test_unborn_branch_is_not_confused_with_other_refs(self):
        scratch = self.add_repo("scratch", {})
        options = SyncOptions("preserve", None, None, "none", (scratch.name,))
        config = load_config(self.root, options.excludes)
        for branch in ("main\N{NO-BREAK SPACE}", "draft", "tracked-draft"):
            with self.subTest(branch=branch):
                if branch == "draft":
                    # Porcelain disallows this name, but a repository can contain the ref.
                    self.git(scratch, "update-ref", "refs/tags/HEAD", "refs/heads/main")
                elif branch == "tracked-draft":
                    self.git(scratch, "update-ref", "-d", "refs/tags/HEAD")
                    self.git(scratch, "update-ref", "refs/heads/HEAD", "refs/heads/main")
                    self.git(scratch, "config", f"branch.{branch}.remote", "origin")
                    self.git(scratch, "config", f"branch.{branch}.merge", "refs/heads/main")
                self.git(scratch, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
                plan = plan_sync(config, self.runner, self.nix, options)
                repo, = (repo for repo in plan.repositories if repo.path == scratch)
                self.assertEqual(repo.branch, branch)
                self.assertIsNone(repo.head)
                with self.assertRaisesRegex(FlurryError, "scratch:.*no commits"):
                    plan_sync(load_config(self.root, ()), self.runner, self.nix, self.preserve)

    def test_trial_cleanup_error_warns_without_failing_publication(self):
        self.add_repo("b", {}, flake=False)
        (self.root / "flurry.toml").write_text('[repositories.a]\n[repositories.b]\n')
        self.git(self.repo, "commit", "--allow-empty", "-m", "publish before cleanup")
        head = self.git(self.repo, "rev-parse", "HEAD")
        finish = Journal.finish

        def replace_trial(journal, status, detail):
            finish(journal, status, detail)
            if status == "complete":
                trial = Path(journal.document["repositories"]["a"]["trial"])
                trial.rename(trial.with_name("retained-trial"))
                trial.symlink_to(self.repo)

        output, diagnostics = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, self.env, clear=True), patch.object(Journal, "finish", new=replace_trial),
              contextlib.redirect_stdout(output), contextlib.redirect_stderr(diagnostics)):
            status = main(["sync", "--root", str(self.root), "--preserve", "--check", "none", "--json"])
        self.assertEqual(status, 0, diagnostics.getvalue())
        saved = self.journal()
        self.assertEqual(saved["status"], "complete")
        self.assertEqual(json.loads(output.getvalue()), saved)
        entries = saved["repositories"]
        self.assertIn(f"Warning: publication complete, but trial cleanup failed for {entries['a']['trial']}", diagnostics.getvalue())
        self.assertTrue(Path(entries["a"]["trial"]).is_symlink())
        self.assertFalse(Path(entries["b"]["trial"]).exists())
        self.assertEqual(self.remote_head("a"), head)
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), head)
        with self.assertRaisesRegex(FlurryError, "this run is already complete"):
            self.sync.resume(load_config(self.root, ()), saved["id"])

    def test_common_push_tips_need_no_refetch_but_still_push_and_verify(self):
        hook = self.repo / ".git/hooks/pre-push"
        audit = self.directory / "pushes"
        hook.write_text(f'#!/bin/sh\nprintf "push\\n" >> "{audit}"\n')
        hook.chmod(0o755)
        for advancing in (False, True):
            with self.subTest(advancing=advancing):
                if advancing:
                    self.git(self.repo, "commit", "--allow-empty", "-m", "local work")
                head = self.git(self.repo, "rev-parse", "HEAD")
                call = self.runner.call
                with patch.object(self.runner, "call", wraps=call) as trace:
                    result = self.run_sync(self.preserve)
                self.assertEqual(result.document["status"], "complete")
                commands = [entry.args[0] for entry in trace.call_args_list]
                observations = [args for args in commands if "ls-remote" in args]
                self.assertEqual(len(observations), 3)
                self.assertEqual(observations[0][2], observations[1][2])
                self.assertNotEqual(observations[1][2], str(self.repo))
                push, = (args for args in commands if "push" in args and "--recurse-submodules=no" in args)
                self.assertLess(commands.index(push), commands.index(observations[-1]))
                self.assertEqual(observations[-1][2], str(self.repo))
                self.assertFalse(any(args[-1].endswith(":refs/flurry/push-base") for args in commands))
                after_first_advertisement = commands[commands.index(observations[0]) + 1:]
                ancestry = [args for args in after_first_advertisement if "merge-base" in args and args[-1] == head]
                self.assertEqual(len(ancestry), 2 if advancing else 0)
                self.assertFalse(any("stash" in args and "push" in args for args in commands))
                self.assertEqual(self.remote_head("a"), head)
        self.assertEqual(audit.read_text().splitlines(), ["push", "push"])

    def test_pushurl_is_verified_by_exact_ref_when_only_a_suffix_matches_initially(self):
        _, origin, _ = self.repos["a"]
        initial = self.remote_head("a")
        mirror = self.directory / "mirror.git"
        self.git(self.directory, "clone", "--bare", str(origin), str(mirror))
        self.git(self.repo, "remote", "add", "publisher", mirror.as_uri())
        self.git(self.repo, "remote", "set-url", "--push", "publisher", origin.as_uri())
        ref = "refs/heads/release"
        suffix_ref = "refs/heads/topic/" + ref
        self.git(origin, "update-ref", suffix_ref, initial)
        (self.root / "flurry.toml").write_text(f'[repositories.a]\npush_remote = "publisher"\npush_ref = "{ref}"\n')
        hook = self.repo / ".git/hooks/pre-push"
        audit = self.directory / "push-arguments"
        hook.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{audit}"\n')
        hook.chmod(0o755)
        self.git(self.repo, "commit", "--allow-empty", "-m", "publish a new branch")
        head = self.git(self.repo, "rev-parse", "HEAD")
        journal = self.run_sync(self.preserve)
        self.assertEqual(journal.document["status"], "complete")
        self.assertEqual(self.git(origin, "rev-parse", ref), head)
        self.assertEqual(self.git(origin, "rev-parse", suffix_ref), initial)
        self.assertEqual(self.git(mirror, "ls-remote", "--refs", "--", str(mirror), ref), "")
        self.assertEqual(audit.read_text().splitlines(), ["publisher", origin.as_uri()])

    def test_different_baseline_ref_fetches_the_push_tip_even_if_already_local(self):
        _, origin, seed = self.repos["a"]
        baseline = self.remote_head("a")
        self.git(origin, "update-ref", "refs/heads/baseline", baseline)
        self.git(seed, "commit", "--allow-empty", "-m", "published since baseline")
        self.git(seed, "push", "origin", "main")
        self.git(self.repo, "pull", "--ff-only")
        self.git(self.repo, "commit", "--allow-empty", "-m", "publish next commit")
        (self.root / "flurry.toml").write_text('[repositories.a]\nrebase_onto = "origin/baseline"\n')
        call = self.runner.call
        with patch.object(self.runner, "call", wraps=call) as trace:
            journal = self.run_sync(self.preserve)
        self.assertEqual(journal.document["status"], "complete")
        fetches = [entry.args[0] for entry in trace.call_args_list if entry.args[0][-1].endswith(":refs/flurry/push-base")]
        self.assertEqual(len(fetches), 2)
        self.assertEqual(self.remote_head("a"), self.git(self.repo, "rev-parse", "HEAD"))

    def test_second_advertisement_rejects_a_remote_move_before_promotion(self):
        _, _, seed = self.repos["a"]
        self.git(self.repo, "commit", "--allow-empty", "-m", "local work")
        local = self.git(self.repo, "rev-parse", "HEAD")
        self.git(seed, "commit", "--allow-empty", "-m", "independent work")
        remote = self.git(seed, "rev-parse", "HEAD")
        call = self.runner.call
        advertised = 0

        def advance_after_first_advertisement(args, *rest):
            nonlocal advertised
            result = call(args, *rest)
            if "ls-remote" in args:
                advertised += 1
                if advertised == 1:
                    self.git(seed, "push", "origin", "main")
            return result

        with patch.object(self.runner, "call", side_effect=advance_after_first_advertisement):
            with self.assertRaisesRegex(FlurryError, "a: planned push is not fast-forward: origin/refs/heads/main is at " + remote):
                self.run_sync(self.preserve)
        self.assertEqual(advertised, 2)
        self.assertEqual(self.remote_head("a"), remote)
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), local)
        self.assertEqual(self.git(self.repo, "for-each-ref", "refs/flurry/"), "")
        self.assertEqual(self.journal()["action"], "locking:a")

    def test_remote_rewritten_before_the_baseline_fetch_is_rehearsed_and_published(self):
        _, origin, seed = self.repos["a"]
        base = self.remote_head("a")
        (seed / "replaced.txt").write_text("to be replaced\n")
        self.git(seed, "add", "replaced.txt")
        self.git(seed, "commit", "-m", "published, then replaced")
        self.git(seed, "push", "origin", "main")
        replaced = self.git(seed, "rev-parse", "HEAD")
        self.git(seed, "reset", "--hard", base)
        (seed / "remote.txt").write_text("independent work\n")
        self.git(seed, "add", "remote.txt")
        self.git(seed, "commit", "-m", "independent work")
        rewritten = self.git(seed, "rev-parse", "HEAD")
        (self.repo / "local.txt").write_text("local work\n")
        self.git(self.repo, "add", "local.txt")
        self.git(self.repo, "commit", "-m", "local work")

        def rewrite_before_the_fetch(args):
            if "clone" in args:
                self.git(seed, "push", "--force", "origin", "main")

        with self.observed(after_command=rewrite_before_the_fetch):
            self.assertEqual(self.run_sync(self.preserve).document["status"], "complete")
        self.assertEqual(self.remote_head("a"), self.git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD^"), rewritten)
        self.assertEqual(self.runner.git_status(origin, "merge-base", "--is-ancestor", replaced, "main", allowed=(0, 1)), 1)
        self.assertEqual(self.git(origin, "ls-tree", "--name-only", "main"), "edit.txt\nlocal.txt\nremote.txt")

    def test_final_rehearsal_failure_remains_resumable_with_dirty_work_preserved(self):
        (self.repo / "edit.txt").write_text("staged\n")
        self.git(self.repo, "add", "edit.txt")
        (self.repo / "edit.txt").write_text("unstaged\n")
        untracked = self.repo / "untracked"
        untracked.write_bytes(b"private\x00\xff")
        call = self.runner.call
        advertised = 0

        def dirty_trial_after_second_advertisement(args, *rest):
            nonlocal advertised
            result = call(args, *rest)
            if "ls-remote" in args:
                advertised += 1
                if advertised == 2:
                    (Path(args[2]) / "late-file").write_text("trial changed\n")
            return result

        with patch.object(self.runner, "call", side_effect=dirty_trial_after_second_advertisement):
            with self.assertRaisesRegex(FlurryError, "Restore rehearsal requires a clean trial"):
                self.run_sync(self.preserve)
        failed = self.journal()
        self.assertEqual(failed["action"], "locking:a")
        self.assertEqual(self.git(self.repo, "for-each-ref", "refs/flurry/"), "")
        retained = Path(failed["repositories"]["a"]["trial"]) / "late-file"
        self.assertEqual(retained.read_text(), "trial changed\n")
        resumed = self.sync.resume(load_config(self.root, ()), failed["id"])
        self.assertEqual(resumed.document["status"], "complete")
        self.assertEqual(list(resumed.directory.glob("trial-*")), [])
        self.assertEqual(retained.read_text(), "trial changed\n")
        self.assertEqual(self.git(self.repo, "show", ":edit.txt"), "staged")
        self.assertEqual((self.repo / "edit.txt").read_text(), "unstaged\n")
        self.assertEqual(untracked.read_bytes(), b"private\x00\xff")

    def test_clean_porcelain_does_not_prove_the_final_checkout_matches(self):
        initial = self.remote_head("a")
        (self.repo / ".gitattributes").write_text("edit.txt text eol=lf\n")
        self.git(self.repo, "add", ".gitattributes")
        self.git(self.repo, "commit", "-m", "text attributes")
        commit_lock = self.sync.git.commit_lock
        for change, reason in (
            ("normalized bytes", "Final restore rehearsal"),
            ("hidden untracked", r"Restore rehearsal requires a clean trial.*\?\? late-file"),
        ):
            with self.subTest(change=change):
                def alter_trial(item):
                    commit_lock(item)
                    if change == "normalized bytes":
                        (item.trial / "edit.txt").write_bytes(b"base\r\n")
                        self.git(item.trial, "add", "edit.txt")
                    else:
                        self.git(item.trial, "config", "status.showUntrackedFiles", "no")
                        (item.trial / "late-file").write_text("not rehearsed\n")
                    self.assertEqual(self.git(item.trial, "status", "--porcelain"), "")

                with patch.object(self.sync.git, "commit_lock", side_effect=alter_trial):
                    with self.assertRaisesRegex(FlurryError, reason):
                        self.run_sync(self.preserve)
                self.assertEqual(self.remote_head("a"), initial)
                self.assertEqual(self.git(self.repo, "for-each-ref", "refs/flurry/"), "")

    def assert_unchanged_push_refuses_drift(self, mutate, reason='Source changed during rehearsal'):
        audit = self.directory / "pushed"
        hook = self.repo / ".git/hooks/pre-push"
        hook.write_text(f'#!/bin/sh\ntouch "{audit}"\n')
        hook.chmod(0o755)
        action = Journal.action

        def mutate_at_push(journal, name):
            action(journal, name)
            if name == "pushing:a":
                mutate()

        with patch.object(Journal, "action", new=mutate_at_push):
            with self.assertRaisesRegex(FlurryError, reason):
                self.run_sync(self.preserve)
        self.assertFalse(audit.exists())
        failed = self.journal()
        self.assertNotIn("recovery", failed["repositories"]["a"])
        self.assertEqual(self.git(self.repo, "for-each-ref", "refs/flurry/"), "")
        with self.assertRaisesRegex(FlurryError, "checkout changed"):
            self.sync.resume(load_config(self.root, ()), failed["id"])

    def test_unchanged_push_refuses_same_tip_stash_reflog_drift(self):
        self.user_stashes(self.repo)
        top = self.git(self.repo, 'rev-parse', 'refs/stash')
        self.assert_unchanged_push_refuses_drift(lambda: self.git(self.repo, 'stash', 'drop', 'stash@{1}'))
        self.assertEqual(self.git(self.repo, 'rev-parse', 'refs/stash'), top)

    def test_unchanged_push_rechecks_the_global_merge_attributes(self):
        rules = self.global_merge_rules()
        self.assert_unchanged_push_refuses_drift(lambda: rules.write_text('*.nix merge=other\n'), 'Final restore rehearsal')

    def test_unchanged_push_refuses_a_same_bytes_global_attribute_retarget(self):
        rules = self.global_merge_rules()
        link = rules.parent / 'git/attributes'
        moved = rules.with_name('replacement')
        moved.write_bytes(rules.read_bytes())

        def retarget():
            link.unlink()
            link.symlink_to(moved)

        self.assert_unchanged_push_refuses_drift(retarget, 'Final restore rehearsal')

    def test_unchanged_push_detects_edit_with_same_head(self):
        path = self.repo / "edit.txt"
        self.assert_unchanged_push_refuses_drift(
            lambda: path.write_text("concurrent edit\n"),
            rf"^a: publishing to origin/refs/heads/main: Source changed during rehearsal: {re.escape(str(self.repo))}: working files changed: edit\.txt\n")
        self.assertEqual(path.read_text(), "concurrent edit\n")

    def test_failed_push_names_the_repository_the_destination_and_the_command(self):
        hook = self.repo / ".git/hooks/pre-push"
        hook.write_text("#!/bin/sh\necho 'policy says no' >&2\nexit 1\n")
        hook.chmod(0o755)
        self.git(self.repo, "commit", "--allow-empty", "-m", "local work")
        with self.assertRaises(FlurryError) as failure:
            self.run_sync(self.preserve)
        lines = str(failure.exception).splitlines()
        self.assertEqual(lines[0], "a: publishing to origin/refs/heads/main: git failed (1): policy says no")
        command, = (line for line in lines if line.startswith("  command: "))
        self.assertIn(f"git -C {shlex.quote(str(self.repo))} ", command)
        self.assertRegex(command, r" push --recurse-submodules=no -- origin [0-9a-f]{40}:refs/heads/main$")
        run = next((self.root / ".flurry" / "runs").glob("*/run.json"))
        self.assertEqual(lines[-2:], [f"Published: none. Not published: a. Run journal/recovery data: {run}",
                                      "No published history was rolled back."])

    def test_unchanged_push_detects_branch_switch_with_same_head(self):
        self.assert_unchanged_push_refuses_drift(lambda: self.git(self.repo, "checkout", "-b", "other"))
        self.assertEqual(self.git(self.repo, "symbolic-ref", "HEAD"), "refs/heads/other")

    def test_late_trial_config_change_names_the_trial_and_refuses_publication(self):
        original = self.remote_head('a')
        self.git(self.repo, 'commit', '--allow-empty', '-m', 'local work')
        action = Journal.action

        def change_trial_config(journal, name):
            action(journal, name)
            if name == 'pushing:a':
                trial = Path(journal.document['repositories']['a']['trial'])
                self.git(trial, 'config', '--local', 'branch.main.vscode-merge-base', 'origin/main')

        with patch.object(Journal, 'action', new=change_trial_config):
            with self.assertRaises(FlurryError) as failure:
                self.run_sync(self.preserve)
        trial = self.journal()['repositories']['a']['trial']
        self.assertEqual(str(failure.exception).splitlines()[0],
                         f'a: Final restore rehearsal no longer matches the prepared trial: {trial}: '
                         f'the Git configuration or repository layout changed: {trial}')
        self.assertEqual(self.remote_head('a'), original)

    def test_unchanged_push_refuses_late_private_trial_mutation(self):
        original = self.remote_head("a")
        self.git(self.repo, "commit", "--allow-empty", "-m", "ready to publish")
        action = Journal.action

        def change_trial(journal, name):
            action(journal, name)
            if name == "pushing:a":
                trial = Path(journal.document["repositories"]["a"]["trial"])
                (trial / "edit.txt").write_text("changed after validation\n")

        with patch.object(Journal, "action", new=change_trial):
            with self.assertRaisesRegex(FlurryError, "trial|rehearsal"):
                self.run_sync(self.preserve)
        self.assertEqual(self.remote_head("a"), original)

    def test_ahead_checkout_with_inert_root_and_nested_attributes_needs_no_stash(self):
        nested = self.repo / "patches"
        nested.mkdir()
        (self.repo / ".gitattributes").write_bytes(b"*.age binary\n")
        (nested / ".gitattributes").write_bytes(b"# Preserve patch whitespace.\n*.patch -whitespace\n")
        (self.repo / "secret.age").write_bytes(b"cipher\x00\r\n")
        (nested / "feature.patch").write_bytes(b"context \r\n")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-m", "inert attribute rules")
        self.git(self.repo, "push", "origin", "main")
        (self.repo / "edit.txt").write_text("local work\n")
        self.git(self.repo, "commit", "-am", "advance locally")
        head = self.git(self.repo, "rev-parse", "HEAD")
        expected = {"secret.age": b"cipher\x00\r\n", "patches/feature.patch": b"context \r\n"}
        observed = {}
        verify_trial = self.sync.git.verify_trial

        def record_bytes(item):
            verify_trial(item)
            observed.update({name: (item.trial / name).read_bytes() for name in expected})

        with self.observed() as commands, patch.object(self.sync.git, "verify_trial", side_effect=record_bytes):
            result = self.run_sync(self.preserve)
        self.assertEqual(self.remote_head("a"), head)
        self.assertEqual(observed, expected)
        self.assertFalse(Path(result.document["repositories"]["a"]["trial"]).exists())
        self.assertFalse(any("stash" in args and "push" in args for args in commands))

    def test_clean_local_head_does_not_skip_filter_validation_of_the_fetched_ancestor(self):
        _, origin, seed = self.repos["a"]
        (seed / ".gitattributes").write_text("edit.txt filter=filter-in-fetched-tree\n")
        self.git(seed, "add", ".gitattributes")
        self.git(seed, "commit", "-m", "filtered baseline")
        self.git(seed, "push", "origin", "main")
        self.git(self.repo, "pull", "--ff-only")
        self.git(self.repo, "rm", ".gitattributes")
        self.git(self.repo, "commit", "-m", "unfiltered local work")
        remote = self.git(origin, "rev-parse", "refs/heads/main")
        with self.assertRaisesRegex(FlurryError, "filter-in-fetched-tree"):
            self.run_sync(self.preserve)
        self.assertEqual(self.remote_head("a"), remote)

    def assert_ancestor_attributes_guarded(self, location):
        previous = self.repo / "retired" / "data"
        previous.mkdir(parents=True)
        (previous / "file.bin").write_bytes(b"original\n")
        self.git(self.repo, "add", "retired")
        (self.repo / ".gitignore").write_text("retired/\n")
        self.git(self.repo, "add", ".gitignore")
        self.git(self.repo, "commit", "-m", "publish a nested tree")
        self.git(self.repo, "push", "origin", "main")
        original = self.remote_head("a")
        self.git(self.repo, "rm", "-r", "retired")
        self.git(self.repo, "commit", "-m", "retire the directory locally")
        action = Journal.action

        def add_attributes(journal, name):
            action(journal, name)
            if name == "pushing:a":
                repo = self.repo if location == "source" else Path(journal.document["repositories"]["a"]["trial"])
                path = repo / "retired/data/.gitattributes"
                path.parent.mkdir(parents=True)
                path.write_text("*.bin filter=late-driver\n")
                self.assertEqual(self.git(repo, "status", "--porcelain"), "")

        with patch.object(Journal, "action", new=add_attributes):
            with self.assertRaisesRegex(FlurryError, "Source changed|rehearsal"):
                self.run_sync(self.preserve)
        self.assertEqual(self.remote_head("a"), original)
        self.assertEqual(self.git(self.repo, "for-each-ref", "refs/flurry/"), "")

    def test_ahead_source_rechecks_ignored_attributes_along_baseline_only_paths(self):
        self.assert_ancestor_attributes_guarded("source")

    def test_ahead_trial_rechecks_ignored_attributes_along_baseline_only_paths(self):
        self.assert_ancestor_attributes_guarded("trial")

    def test_head_is_checked_after_the_last_source_index_observation(self):
        old = self.remote_head("a")
        next_head = self.git(self.repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "same tree")
        call, action = self.runner.call, Journal.action
        pushing = False
        changed = False

        def phase(journal, name):
            nonlocal pushing
            action(journal, name)
            pushing = name == "pushing:a"

        def late_head(args, *rest):
            nonlocal changed
            result = call(args, *rest)
            if pushing and not changed and "ls-files" in args and str(self.repo) in args:
                changed = True
                self.git(self.repo, "update-ref", "refs/heads/main", next_head)
            return result

        with patch.object(Journal, "action", new=phase), patch.object(self.runner, "call", side_effect=late_head):
            with self.assertRaisesRegex(FlurryError, "Source changed|HEAD changed"):
                self.run_sync(self.preserve)
        self.assertTrue(changed)
        self.assertEqual(self.remote_head("a"), old)

    def test_duplicate_discovered_names_are_rejected_before_rehearsal(self):
        (self.repo / 'flake.nix').write_text('{ outputs = _: {}; }\n')
        self.git(self.repo, 'add', 'flake.nix')
        self.git(self.repo, 'commit', '-m', 'make this checkout discoverable')
        self.git(self.repo, 'push', 'origin', 'main')
        head = self.remote_head('a')
        other = self.root / 'other'
        self.git(self.root, 'clone', str(self.repos['a'][1]), str(other))
        self.git(other, 'config', 'fixture.label', 'other')
        (other / 'edit.txt').write_text('staged\n')
        self.git(other, 'add', 'edit.txt')
        (other / 'edit.txt').write_text('unstaged\n')
        (self.root / 'flurry.toml').write_text('[repositories.a]\npath = "other"\n')
        with patch.object(self.runner, 'call', wraps=self.runner.call) as trace:
            with self.assertRaisesRegex(FlurryError, 'Duplicate repository name'):
                self.run_sync(self.preserve)
        commands = [entry.args[0] for entry in trace.call_args_list]
        self.assertFalse(any(set(args).intersection({'clone', 'fetch', 'push'}) for args in commands))
        self.assertFalse((self.root / '.flurry/runs').exists())
        self.assertEqual(self.remote_head('a'), head)
        self.assertEqual(self.git(other, 'show', ':edit.txt'), 'staged')
        self.assertEqual((other / 'edit.txt').read_text(), 'unstaged\n')

    def test_ambiguous_branch_preserves_native_symbolic_ref_abbreviation(self):
        for ref in ("refs/remotes/main", "refs/tags/main"):
            with self.subTest(ref=ref):
                self.git(self.repo, "update-ref", ref, "HEAD")
                branch = self.git(self.repo, "symbolic-ref", "--short", "HEAD")
                plan = plan_sync(load_config(self.root, ()), self.runner, self.nix, self.preserve)
                self.assertEqual(plan.targets[0].repository.branch, branch)
                self.assertEqual(plan.targets[0].push_ref, "refs/heads/" + branch)

    def test_changed_fetch_url_cannot_certify_a_stale_clean_baseline(self):
        _, origin, seed = self.repos["a"]
        other = self.directory / "advanced.git"
        self.git(self.directory, "clone", "--bare", str(origin), str(other))
        self.git(seed, "commit", "--allow-empty", "-m", "advance the replacement baseline")
        self.git(seed, "push", str(other), "main")
        self.git(self.repo, "remote", "set-url", "--push", "origin", str(origin))
        self.assertNotEqual(self.git(other, "rev-parse", "main"), self.remote_head("a"))
        initial = self.remote_head("a")
        call = self.runner.call
        changed = False

        def switch_after_origin_read(args, *rest):
            nonlocal changed
            result = call(args, *rest)
            if not changed and str(self.repo) in args and args[-3:] == ["remote", "get-url", "origin"]:
                changed = True
                self.git(self.repo, "remote", "set-url", "origin", str(other))
            return result

        with patch.object(self.runner, "call", side_effect=switch_after_origin_read):
            with self.assertRaisesRegex(FlurryError, "changed"):
                self.run_sync(self.preserve)
        self.assertTrue(changed)
        self.assertEqual(self.remote_head("a"), initial)
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), initial)
        self.assertFalse(any(event.startswith("Publishing") for event in self.events))

    def test_symbolic_head_is_preserved_when_a_tag_is_also_named_head(self):
        head = self.remote_head("a")
        self.git(self.repo, "update-ref", "refs/tags/HEAD", head)
        self.assertEqual(self.run_sync(self.preserve).document["status"], "complete")
        self.assertEqual(self.git(self.repo, "symbolic-ref", "HEAD"), "refs/heads/main")
        self.assertEqual(self.remote_head("a"), head)

    def test_branch_name_can_contain_a_unicode_line_separator(self):
        branch = "a\u2028b"
        self.git(self.repo, "checkout", "-b", branch)
        self.git(self.repo, "push", "--set-upstream", "origin", branch)
        self.assertEqual(self.run_sync(self.preserve).document["status"], "complete")

    def test_source_only_sentinel_ignore_is_irrelevant_without_source_promotion(self):
        (self.repo / ".git/info/exclude").write_text(".flurry-*\n")
        self.assertEqual(self.run_sync(self.preserve).document["status"], "complete")

    def test_nonflake_provider_can_retain_a_dangling_tracked_lock_symlink(self):
        (self.repo / "flake.lock").symlink_to("not-a-flake")
        self.git(self.repo, "add", "flake.lock")
        self.git(self.repo, "commit", "-m", "unrelated symlink")
        self.git(self.repo, "push", "origin", "main")
        self.assertEqual(self.run_sync(self.preserve).document["status"], "complete")
        self.assertEqual(os.readlink(self.repo / "flake.lock"), "not-a-flake")

    def test_external_attributes_path_is_not_truncated_at_a_vertical_tab(self):
        directory = self.directory / "real\vxdg"
        (directory / "git").mkdir(parents=True)
        (directory / "git/attributes").write_text("edit.txt filter=external-fidelity-test\n")
        self.runner.environment["XDG_CONFIG_HOME"] = str(directory)
        with self.assertRaisesRegex(FlurryError, "external-fidelity-test"):
            self.run_sync(self.preserve)

    def test_intent_to_add_at_a_committed_empty_blob_is_not_clean(self):
        name = "empty"
        (self.repo / name).touch()
        self.git(self.repo, "add", name)
        self.git(self.repo, "commit", "-m", "space for data")
        self.git(self.repo, "push", "origin", "main")
        staged = self.git(self.repo, "ls-files", "--stage", "--", name)
        self.git(self.repo, "rm", "--cached", name)
        self.git(self.repo, "add", "--intent-to-add", name)
        self.assertEqual(self.git(self.repo, "ls-files", "--stage", "--", name), staged)
        with self.assertRaisesRegex(FlurryError, "Intent-to-add"):
            self.run_sync(self.preserve)

    def test_published_checkpoint_records_edits_made_by_the_source_push_hook(self):
        b = self.add_repo("b", {}, flake=False)
        (self.root / "flurry.toml").write_text('[repositories.a]\n[repositories.b]\n')
        first = self.repo / ".git/hooks/pre-push"
        first.write_text("#!/bin/sh\nprintf 'hook edit\\n' > edit.txt\n")
        first.chmod(0o755)
        second = b / ".git/hooks/pre-push"
        second.write_text("#!/bin/sh\nexit 1\n")
        second.chmod(0o755)
        with self.assertRaisesRegex(FlurryError, "Published: a"):
            self.run_sync(self.preserve)
        saved = self.journal()
        self.assertEqual((self.repo / "edit.txt").read_text(), "hook edit\n")
        second.unlink()
        (self.repo / "edit.txt").write_text("later edit\n")
        with self.assertRaisesRegex(FlurryError, "checkout changed"):
            self.sync.resume(load_config(self.root, ()), saved["id"])
        (self.repo / "edit.txt").write_text("hook edit\n")
        self.assertEqual(self.sync.resume(load_config(self.root, ()), saved["id"]).document["status"], "complete")

    def test_collision_guard_checks_refs_created_at_the_promotion_journal_boundary(self):
        initial = self.remote_head("a")
        seed = self.repos["a"][2]
        self.git(seed, "commit", "--allow-empty", "-m", "upstream work")
        self.git(seed, "push", "origin", "HEAD:refs/heads/baseline")
        (self.root / "flurry.toml").write_text('[repositories.a]\nrebase_onto = "origin/baseline"\n')
        candidate = self.git(seed, "rev-parse", "HEAD")
        suffix = hashlib.sha256(str(self.repo).encode()).hexdigest()[:16]
        save = Journal.save

        def create_ref_after_promotion_save(journal):
            save(journal)
            if journal.document["action"] == "promoting:a" and journal.document["status"] == "running":
                recorded = json.loads(journal.path.read_text())
                self.assertEqual(recorded["repositories"]["a"]["head"], candidate)
                ref = f"refs/flurry/{journal.run_id}/{suffix}/remaining"
                self.git(self.repo, "update-ref", ref, initial)

        with patch.object(Journal, "save", new=create_ref_after_promotion_save):
            with self.assertRaisesRegex(FlurryError, "Recovery ref already exists"):
                self.run_sync(self.preserve)
        ref = f"refs/flurry/{self.journal()['id']}/{suffix}/remaining"
        self.assertEqual(self.git(self.repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/flurry/"), f"{ref} {initial}")
        self.assertEqual(self.remote_head("a"), initial)

    def test_promotion_journal_failure_aborts_before_importing_recovery_refs(self):
        _, _, seed = self.repos["a"]
        initial = self.git(self.repo, "rev-parse", "HEAD")
        (self.repo / "edit.txt").write_text("retained\n")
        self.git(seed, "commit", "--allow-empty", "-m", "upstream work")
        self.git(seed, "push", "origin", "main")
        upstream = self.remote_head("a")
        save = Journal.save

        def fail_promotion_save(journal):
            if journal.document["action"] == "promoting:a" and journal.document["status"] == "running":
                self.assertEqual(journal.document["repositories"]["a"]["head"], upstream)
                raise OSError("promotion journal write failed")
            save(journal)

        with patch.object(Journal, "save", new=fail_promotion_save):
            with self.assertRaisesRegex(FlurryError, "promotion journal write failed"):
                self.run_sync(self.preserve)
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), initial)
        self.assertEqual(self.git(self.repo, "for-each-ref", "refs/flurry/"), "")
        self.assertEqual(self.git(self.repo, "stash", "list"), "")
        self.assertEqual((self.repo / "edit.txt").read_text(), "retained\n")
        self.assertEqual(self.remote_head("a"), upstream)


@unittest.skipUnless(shutil.which("nix") and os.environ.get("FLURRY_REAL_NIX") != "0", "real-Nix leg explicitly disabled or Nix unavailable")
class InputUpdateTests(SyncFixture, unittest.TestCase):
    """Effectual Good-Communication: local Git remotes and real Nix locks."""

    def advance(self, name, content):
        seed = self.repos[name][2]
        (seed / "edit.txt").write_text(content + "\n")
        self.git(seed, "commit", "-am", content)
        self.git(seed, "push", "origin", "main")
        return self.remote_head(name)

    def lock_nodes(self, path):
        lock = json.loads((path / "flake.lock").read_text())
        nodes = lock["nodes"]
        return {key: nodes[ref] for key, ref in nodes[lock["root"]]["inputs"].items() if isinstance(ref, str)}

    def test_plan_and_dry_run_list_update_targets_without_fetching(self):
        self.add_repo("upstream", {}, workspace=False)
        self.add_repo("a", {"nixpkgs": "upstream"})
        self.add_repo("b", {"nixpkgs": "upstream"})
        self.add_repo("no-input", {})
        self.add_repo("skip", {"nixpkgs": "upstream"})
        snapshots = {name: self.remote_head(name) for name in self.repos}
        for command in (["plan"], ["sync", "--dry-run"]):
            with self.subTest(command=command):
                output, errors = io.StringIO(), io.StringIO()
                with patch.dict(os.environ, self.env), contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                    result = main([*command, "--root", str(self.root), "--json", "--verbose", "--exclude", "skip",
                                   "--update-input", "nixpkgs", "--update-input", "nixpkgs"])
                self.assertEqual(result, 0, errors.getvalue())
                plan = json.loads(output.getvalue())
                self.assertTrue(plan["provisional"])
                self.assertEqual([entry["input"] for entry in plan["input_updates"]], ["nixpkgs"])
                self.assertEqual(plan["input_updates"][0]["repositories"], ["a", "b"])
                self.assertNotRegex(errors.getvalue(), r" (?:--refresh|prefetch|ls-remote|fetch|push)( |\n)")
        self.assertFalse((self.root / ".flurry").exists())
        self.assertEqual(snapshots, {name: self.remote_head(name) for name in self.repos})

    def test_plan_and_sync_report_the_actual_git_pin_changes(self):
        def pin(locked):
            return {"revision": locked["rev"],
                    "last_modified": datetime.fromtimestamp(locked["lastModified"], timezone.utc).isoformat()}

        self.runner.environment.update(GIT_AUTHOR_DATE="2024-01-02T03:04:05Z", GIT_COMMITTER_DATE="2024-01-02T03:04:05Z")
        self.add_repo("external", {}, workspace=False)
        self.add_repo("provider", {})
        app = self.add_repo("app", {"external": "external", "local": "provider"})
        old = {name: pin(node["locked"]) for name, node in self.lock_nodes(app).items()}
        self.runner.environment.update(GIT_AUTHOR_DATE="2024-02-03T04:05:06Z", GIT_COMMITTER_DATE="2024-02-03T04:05:06Z")
        self.advance("external", "external change")
        self.advance("provider", "provider change")
        output, errors = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, self.env), contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            result = main(["plan", "--root", str(self.root), "--json", "--verbose", "--update-input", "external"])
        self.assertEqual(result, 0, errors.getvalue())
        self.assertEqual({row["input"]: row["current"] for row in json.loads(output.getvalue())["current_pins"]
                          if row["repository"] == "app"}, old)
        self.assertNotRegex(errors.getvalue(), r" (?:--refresh|prefetch|ls-remote|fetch|push)( |\n)")

        options = SyncOptions("preserve", None, None, "eval", (), ("external",))
        journal = self.run_sync(options).document
        actual = {name: pin(node["locked"]) for name, node in self.lock_nodes(app).items()}
        self.assertNotEqual(old, actual)
        self.assertEqual(journal["repositories"]["app"]["input_changes"], [
            {"input": name, "before": old[name], "after": actual[name]} for name in sorted(actual)
        ])
        for name in actual:
            self.assertTrue(any(f"app.{name}" in line and old[name]["revision"][:12] in line
                                and actual[name]["revision"][:12] in line and actual[name]["last_modified"] in line
                                for line in self.events), self.events)
        unchanged = self.run_sync(options).document
        self.assertFalse(unchanged["repositories"]["app"].get("input_changes"))

    def test_wildcard_plan_skips_ineligible_inputs_and_excluded_providers(self):
        self.add_repo("frozen", {})
        self.add_repo("external", {}, workspace=False)
        app = self.add_repo("app", {"track": "external"})
        self.add_repo("excluded", {"track": "external"})
        source = self.lock_nodes(app)["track"]["locked"]
        frozen = self.repos["frozen"][1].as_uri()
        (app / "flake.nix").write_text(f'''{{
          inputs.track.url = "git+{source['url']}?ref=main";
          inputs.alias.follows = "track";
          inputs.pinned.url = "git+{source['url']}?rev={source['rev']}";
          inputs.hashed = {{ type = "git"; url = "{source['url']}"; narHash = "{source['narHash']}"; }};
          inputs.archive.url = "https://example.invalid/dependency.tar.gz";
          inputs.registry.url = "flake:nixpkgs";
          inputs.boundary.url = "git+{frozen}?ref=main";
          outputs = _: {{}};
        }}''')
        self.git(app, "commit", "-am", "declare input boundaries")
        for command in (["plan"], ["sync", "--dry-run"]):
            with self.subTest(command=command):
                output, errors = io.StringIO(), io.StringIO()
                with patch.dict(os.environ, self.env), contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                    result = main([*command, "--root", str(self.root), "--json", "--verbose", "--exclude", "frozen",
                                   "--exclude", "excluded", "--update-input", "*"])
                self.assertEqual(result, 0, errors.getvalue())
                plan = json.loads(output.getvalue())
                self.assertEqual([binding for group in plan["input_updates"] for binding in group["inputs"]],
                                 [{"repository": "app", "input": "track"}])
                self.assertEqual({(item["repository"], item["input"]) for item in plan["input_update_skips"]},
                                 {("app", name) for name in ("alias", "pinned", "hashed", "archive", "registry", "boundary")})
                self.assertNotRegex(errors.getvalue(), r" (?:--refresh|prefetch|ls-remote|fetch|push)( |\n)")
        self.assertFalse((self.root / ".flurry").exists())

    def test_wildcard_refuses_a_direct_name_that_nix_would_read_as_a_nested_path(self):
        self.add_repo("upstream", {}, workspace=False)
        app = self.add_repo("app", {"track": "upstream"})
        declaration = app / "flake.nix"
        declaration.write_text(declaration.read_text().replace("inputs.track.url", 'inputs."track/child".url'))
        self.git(app, "commit", "-am", "declare a direct input with a slash")
        with self.assertRaisesRegex(FlurryError, "top-level input name"):
            plan_sync(load_config(self.root, ()), self.runner, self.nix, SyncOptions("preserve", None, None, "eval", (), ("*",)))

    def test_wildcard_pins_distinct_refs_and_reuses_them_after_interruption(self):
        self.add_repo("upstream", {}, workspace=False)
        provider = self.add_repo("provider", {})
        self.git(provider, "commit", "--allow-empty", "-m", "workspace change")
        provider_head = self.git(provider, "rev-parse", "HEAD")
        a = self.add_repo("a", {"shared": "upstream", "alias-name": "upstream", "local": "provider"})
        b = self.add_repo("b", {"shared": "upstream"})
        first = self.remote_head("upstream")
        main_head = self.advance("upstream", "new main")
        seed = self.repos["upstream"][2]
        self.git(seed, "branch", "stable", first)
        self.git(seed, "push", "origin", "stable")
        declaration = b / "flake.nix"
        declaration.write_text(declaration.read_text().replace("ref=main", "ref=stable"))
        self.nix.update(b, ("shared",))
        self.git(b, "commit", "-am", "follow stable")
        hook = self.repos["b"][1] / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        options = SyncOptions("preserve", None, None, "eval", (), ("*",))
        with patch.object(self.nix, "resolve_revision", wraps=self.nix.resolve_revision) as resolve:
            with self.assertRaisesRegex(FlurryError, "pre-receive hook declined"):
                self.run_sync(options)
            self.assertCountEqual([call.args[1].ref for call in resolve.call_args_list], ["main", "stable"])
        self.assertEqual(self.remote_head("provider"), provider_head)
        self.assertNotEqual(self.advance("upstream", "main after interruption"), main_head)
        self.git(seed, "push", "origin", f"{main_head}:refs/heads/stable")
        failed = json.loads(next(self.root.glob(".flurry/runs/*/run.json")).read_text())
        hook.unlink()
        with patch.object(self.nix, "resolve_revision", side_effect=AssertionError("resume re-resolved a pin")):
            self.assertEqual(self.sync.resume(load_config(self.root, ()), failed["id"]).document["status"], "complete")
        for repo, expected in ((a, {"shared": main_head, "alias-name": main_head, "local": provider_head}),
                               (b, {"shared": first})):
            self.assertEqual({name: source.rev for name, source in self.nix.locked_inputs(repo).items()}, expected)
            self.assertEqual(self.remote_head(repo.name), self.git(repo, "rev-parse", "HEAD"))

    def test_pins_survive_branch_movement_and_resume_without_changing_follows(self):
        self.add_repo("pkgs", {}, workspace=False)
        self.add_repo("hm", {"nixpkgs": "pkgs"}, workspace=False)
        self.add_repo("other", {}, workspace=False)
        deps = {"nixpkgs": "pkgs", "home-manager": "hm", "other": "other"}
        a = self.add_repo("a", deps)
        b = self.add_repo("b", deps)
        declaration = a / "flake.nix"
        declaration.write_text(declaration.read_text().replace("  outputs", '  inputs.home-manager.inputs.nixpkgs.follows = "nixpkgs";\n  outputs'))
        self.git(a, "add", "flake.nix")
        self.nix.update(a, tuple(deps))
        self.git(a, "commit", "-am", "follow the root nixpkgs")
        original = self.lock_nodes(a)
        self.git(b, "rm", "flake.lock")
        self.git(b, "commit", "-m", "defer the initial lock")
        declarations = {repo: (repo / "flake.nix").read_bytes() for repo in (a, b)}
        expected = {"nixpkgs": self.advance("pkgs", "selected pkgs"), "home-manager": self.advance("hm", "selected hm")}
        self.advance("other", "unrequested")
        hook = self.repos["b"][1] / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        old_b = self.remote_head("b")
        moved = []

        def move_upstream(message):
            self.events.append(message)
            if message.startswith("Updating b:") and not moved:
                moved.append(self.advance("pkgs", "newer than selected pkgs"))

        self.sync.report = move_upstream
        options = SyncOptions("preserve", None, None, "eval", (), tuple(expected))
        with self.assertRaisesRegex(FlurryError, r"(?s)pre-receive hook declined.*Published: a"):
            self.run_sync(options)
        self.assertNotEqual(moved, [])
        self.assertNotEqual(moved[0], expected["nixpkgs"])
        self.assertEqual(self.remote_head("b"), old_b)
        self.assertEqual(self.remote_head("a"), self.git(a, "rev-parse", "HEAD"))
        for repo in (a, b):
            self.assertEqual({name: self.nix.locked_inputs(repo)[name].rev for name in expected}, expected)
        failed = json.loads(next(self.root.glob(".flurry/runs/*/run.json")).read_text())
        self.assertEqual(failed["options"]["update_inputs"], list(expected))
        self.assertEqual({name: pin["revision"] for name, pin in failed["input_pins"].items()}, expected)
        self.assertNotIn("input_changes", failed["repositories"]["b"])
        self.assertFalse(any("Published pin b." in message for message in self.events))

        hook.write_text("#!/bin/sh\nexit 0\n")
        a_head = self.remote_head("a")
        # A transient verification failure before a retry reaches publication must not erase the old pin.
        paths = set(self.root.glob(".flurry/runs/*/run.json"))
        with patch.object(self.sync.nix, "check", side_effect=FlurryError("fixture check rejected")):
            with self.assertRaisesRegex(FlurryError, "fixture check rejected"):
                self.sync.resume(load_config(self.root, ()), failed["id"])
        retry_path, = set(self.root.glob(".flurry/runs/*/run.json")) - paths
        retry = json.loads(retry_path.read_text())
        self.assertEqual(self.remote_head("b"), old_b)
        self.assertNotIn("input_changes", retry["repositories"]["b"])
        resumed = self.sync.resume(load_config(self.root, ()), retry["id"])
        self.assertEqual(resumed.document["status"], "complete")
        announced = resumed.document["repositories"]["b"]["input_changes"]
        self.assertEqual({change["input"]: change["after"]["revision"] for change in announced},
                         {name: node["locked"]["rev"] for name, node in self.lock_nodes(b).items()})
        self.assertTrue(all(change["before"] is None for change in announced))
        self.assertTrue(all(any(f"Published pin b.{name}:" in message and revision[:12] in message
                                for message in self.events) for name, revision in expected.items()))
        self.assertEqual(self.remote_head("a"), a_head)
        for repo in (a, b):
            self.assertEqual(self.remote_head(repo.name), self.git(repo, "rev-parse", "HEAD"))
            self.assertEqual(self.git(repo, "status", "--porcelain"), "")
            self.assertEqual((repo / "flake.nix").read_bytes(), declarations[repo])
            self.assertEqual({name: self.nix.locked_inputs(repo)[name].rev for name in expected}, expected)
        actual = self.lock_nodes(a)
        self.assertEqual(actual["home-manager"]["inputs"]["nixpkgs"], ["nixpkgs"])
        self.assertEqual(actual["other"], original["other"])
        for name in expected:
            self.assertEqual(actual[name]["original"], original[name]["original"])

    def test_requested_pins_coexist_with_ordinary_provider_propagation(self):
        upstream = self.add_repo("upstream", {})
        self.add_repo("external", {}, workspace=False)
        a = self.add_repo("a", {"shared": "upstream", "public": "external"})
        b = self.add_repo("b", {"shared": "upstream", "local": "upstream", "public": "external"})
        self.git(upstream, "commit", "--allow-empty", "-m", "ahead of origin")
        expected = self.git(upstream, "rev-parse", "HEAD")
        self.assertNotEqual(expected, self.remote_head("upstream"))
        external = self.advance("external", "new external revision")
        journal = self.run_sync(SyncOptions("preserve", None, None, "eval", (), ("shared", "public")))
        self.assertEqual(list(journal.document["input_pins"]), ["public"])
        self.assertEqual(self.remote_head("upstream"), expected)
        for repo, pins in ((a, {"shared": expected, "public": external}),
                           (b, {"shared": expected, "local": expected, "public": external})):
            self.assertEqual({name: source.rev for name, source in self.nix.locked_inputs(repo).items()}, pins)

    def test_update_does_not_refresh_an_unrequested_hash_pinned_workspace_input(self):
        base = self.add_repo("base", {})
        self.add_repo("external", {}, workspace=False)
        app = self.add_repo("app", {"base": "base", "shared": "external"})
        locked = self.lock_nodes(app)["base"]["locked"]
        declaration = app / "flake.nix"
        declaration.write_text(f'''{{
          inputs.base = {{ type = "git"; url = "{locked['url']}"; ref = "main"; narHash = "{locked['narHash']}"; }};
          inputs.shared.url = "git+{self.repos['external'][1].as_uri()}?ref=main";
          outputs = _: {{}};
        }}''')
        self.git(app, "add", "flake.nix")
        self.nix.update(app, ("base",))
        self.git(app, "commit", "-am", "pin base by hash")
        before = self.lock_nodes(app)["base"]
        self.git(base, "checkout", "-b", "topic")
        self.git(base, "commit", "--allow-empty", "-m", "topic work")
        topic = self.git(base, "rev-parse", "HEAD")
        (self.root / "flurry.toml").write_text('[repositories.base]\nrebase_onto = "origin/main"\n')
        expected = self.advance("external", "new shared revision")
        self.run_sync(SyncOptions("preserve", None, None, "eval", (), ("shared",)))
        self.assertEqual(self.git(self.repos["base"][1], "rev-parse", "refs/heads/topic"), topic)
        self.assertEqual(self.nix.locked_inputs(app)["shared"].rev, expected)
        self.assertEqual(self.lock_nodes(app)["base"], before)

    def test_excluded_transitive_pin_cannot_switch_to_an_already_present_revision(self):
        self.add_repo("frozen", {})
        first = self.remote_head("frozen")
        external = self.add_repo("external", {"frozen": "frozen"}, workspace=False)
        second = self.advance("frozen", "second revision of excluded provider")
        app = self.add_repo("app", {"selected": "external"})
        uri = "git+" + self.repos["frozen"][1].as_uri() + "?ref=main&rev="
        declaration = app / "flake.nix"
        declaration.write_text(f'''{{
          inputs.selected.url = "git+{self.repos['external'][1].as_uri()}?ref=main";
          inputs.first.url = "{uri}{first}";
          inputs.second.url = "{uri}{second}";
          outputs = _: {{}};
        }}''')
        self.git(app, "add", "flake.nix")
        self.nix.update(app, ("first", "second"))
        self.git(app, "commit", "-am", "retain both excluded revisions under different inputs")
        self.git(app, "push", "origin", "main")
        original = self.remote_head("app")
        original_lock = (app / "flake.lock").read_bytes()
        self.nix.update(external, ("frozen",))
        self.git(external, "commit", "-am", "switch the transitive pin")
        self.git(external, "push", "origin", "main")
        self.assertEqual(self.nix.locked_inputs(external)["frozen"].rev, second)
        with self.assertRaisesRegex(FlurryError, "excluded provider boundary"):
            self.run_sync(SyncOptions("preserve", None, None, "eval", ("frozen",), ("selected",)))
        self.assertEqual(self.remote_head("app"), original)
        self.assertEqual((app / "flake.lock").read_bytes(), original_lock)

    def test_rebased_input_cannot_treat_a_workspace_checkout_as_external(self):
        self.add_repo("external", {}, workspace=False)
        self.add_repo("payload", {}, flake=False)
        app = self.add_repo("app", {"shared": "external"})
        consumer = self.repos["app"][2]
        (consumer / "flake.nix").write_text(f'''{{
          inputs.shared = {{ url = "git+{self.repos['payload'][1].as_uri()}?ref=main"; flake = false; }};
          outputs = _: {{}};
        }}''')
        self.git(consumer, "add", "flake.nix")
        self.nix.update(consumer, ("shared",))
        self.git(consumer, "commit", "-am", "incoming switch to the workspace provider")
        self.git(consumer, "push", "origin", "main")
        remote = self.remote_head("app")
        local = self.git(app, "rev-parse", "HEAD")
        self.advance("payload", "new payload revision")
        for excludes, diagnostic in ((('payload',), 'excluded provider payload'), ((), 'Workspace inventory changed')):
            with self.subTest(excludes=excludes):
                options = SyncOptions("preserve", None, None, "eval", excludes, ("shared",))
                with self.assertRaisesRegex(FlurryError, diagnostic):
                    self.run_sync(options)
                self.assertEqual(self.remote_head("app"), remote)
                self.assertEqual(self.git(app, "rev-parse", "HEAD"), local)

    def test_transitive_only_excluded_nonflake_checkout_is_a_boundary(self):
        self.add_repo("payload", {}, flake=False)
        upstream = self.add_repo("upstream", {}, workspace=False)
        (upstream / "flake.nix").write_text(f'''{{
          inputs.payload = {{ url = "git+{self.repos['payload'][1].as_uri()}?ref=main"; flake = false; }};
          outputs = _: {{}};
        }}''')
        self.git(upstream, "add", "flake.nix")
        self.nix.update(upstream, ("payload",))
        self.git(upstream, "commit", "-am", "depend on first payload")
        self.git(upstream, "push", "origin", "main")
        self.add_repo("app", {"shared": "upstream"})
        old_app = self.remote_head("app")
        expected = self.advance("payload", "new payload")
        self.nix.update(upstream, ("payload",))
        self.git(upstream, "commit", "-am", "advance transitive payload")
        self.git(upstream, "push", "origin", "main")
        self.assertEqual(self.nix.locked_inputs(upstream)["payload"].rev, expected)
        with self.assertRaisesRegex(FlurryError, "excluded provider boundary"):
            self.run_sync(SyncOptions("preserve", None, None, "eval", ("payload",), ("shared",)))
        self.assertEqual(self.remote_head("app"), old_app)

    def test_explicit_input_resolution_ignores_user_registry_redirects(self):
        self.add_repo("upstream", {}, workspace=False)
        app = self.add_repo("app", {"shared": "upstream"})
        older = self.remote_head("upstream")
        expected = self.advance("upstream", "actual branch tip")
        registry = self.directory / "config" / "nix" / "registry.json"
        registry.parent.mkdir(parents=True)
        selector = {"type": "git", "url": self.repos["upstream"][1].as_uri(), "ref": "main"}
        registry.write_text(json.dumps({"version": 2, "flakes": [{"exact": True, "from": selector,
                                                                 "to": selector | {"rev": older}}]}))
        self.runner.environment["XDG_CONFIG_HOME"] = str(registry.parent.parent)
        self.runner.environment["NIX_CONFIG"] = "flake-registry =\n"
        self.assertIn(older, self.runner.text(["nix", "--extra-experimental-features", "nix-command flakes",
                                              "registry", "list"], app))
        self.run_sync(SyncOptions("preserve", None, None, "eval", (), ("shared",)))
        self.assertEqual(self.nix.locked_inputs(app)["shared"].rev, expected)

    def test_conflict_introduced_by_rebase_fails_before_publication(self):
        self.add_repo("upstream", {}, workspace=False)
        a = self.add_repo("a", {"shared": "upstream"})
        b = self.add_repo("b", {"shared": "upstream"})
        self.git(a, "commit", "--allow-empty", "-m", "do not publish until validated")
        b_seed = self.repos["b"][2]
        declaration = b_seed / "flake.nix"
        declaration.write_text(declaration.read_text().replace("ref=main", "ref=stable"))
        self.git(b_seed, "commit", "-am", "conflicting ref in the incoming baseline")
        self.git(b_seed, "push", "origin", "main")
        before = {name: self.remote_head(name) for name in ("a", "b")}
        local_b = self.git(b, "rev-parse", "HEAD")
        options = SyncOptions("preserve", None, None, "eval", (), ("shared",))
        plan = plan_sync(load_config(self.root, ()), self.runner, self.nix, options)
        self.assertEqual(list(plan.input_updates[0].consumers), ["a", "b"])
        with self.assertRaisesRegex(FlurryError, "conflicting sources, refs or providers.*\nPublished: none"):
            self.run_sync(options)
        self.assertEqual({name: self.remote_head(name) for name in before}, before)
        self.assertEqual(self.git(b, "rev-parse", "HEAD"), local_b)

    def test_missing_fixed_non_git_and_excluded_inputs_are_refused_offline(self):
        self.add_repo("upstream", {})
        repo = self.add_repo("app", {"shared": "upstream"})
        uri = self.repos["upstream"][1].as_uri()
        original = self.remote_head("app")
        (repo / "flake.nix").write_text(f'''{{
          inputs.shared.url = "git+{uri}?ref=main";
          inputs.fixed.url = "git+{uri}?rev={self.remote_head('upstream')}";
          inputs.non-git.url = "https://example.invalid/dependency.tar.gz";
          inputs.alias.follows = "shared";
          outputs = {{ self, ... }}: {{}};
        }}''')
        self.git(repo, "commit", "-am", "declared boundaries")
        config = load_config(self.root, ("upstream",))
        for name, diagnostic in (("typo", "no selected flake"), ("alias", "follows aliases"), ("shared/child", "top-level"),
                                 ("fixed", "mutable Git"), ("non-git", "mutable Git"), ("shared", "excluded provider")):
            with self.subTest(name=name), self.assertRaisesRegex(FlurryError, diagnostic):
                plan_sync(config, self.runner, self.nix, SyncOptions("preserve", None, None, "eval", config.excludes, (name,)))
        self.assertFalse((self.root / ".flurry").exists())
        self.assertEqual(self.remote_head("app"), original)


@unittest.skipUnless(shutil.which("nix") and os.environ.get("FLURRY_REAL_NIX") != "0", "real-Nix leg explicitly disabled or Nix unavailable")
class SyncTests(SyncFixture, unittest.TestCase):
    def test_ordinary_rehearsal_keeps_merge_rules_and_source_only_stashes(self):
        self.global_merge_rules()
        stashes, heads = {}, {}
        for name, deps, path, rule in (
                ('a', {}, 'patches/.gitattributes', '*.patch -whitespace'),
                ('b', {'a': 'a'}, '.gitattributes', '*.patch -whitespace'),
                ('c', {'a': 'a', 'b': 'b'}, '.gitattributes', '*.age binary')):
            repo = self.add_repo(name, deps)
            attributes = repo / path
            attributes.parent.mkdir(exist_ok=True)
            attributes.write_text(rule + '\n')
            self.git(repo, 'add', path)
            self.git(repo, 'commit', '-m', 'inert tracked attributes')
            self.git(repo, 'push', 'origin', 'main')
            heads[name] = self.remote_head(name)
            stashes[name] = '' if name == 'a' else self.user_stashes(repo)
            hook = repo / '.git/hooks/pre-push'
            hook.write_text(f'#!/bin/sh\nprintf "{name}\\n" >> "{self.directory / "hooks"}"\n')
            hook.chmod(0o755)
            self.assertEqual(self.git(repo, 'check-attr', 'merge', '--', 'flake.lock'), 'flake.lock: merge: mergiraf')
        with patch.object(self.runner, 'call', wraps=self.runner.call) as trace:
            journal = self.run_sync(self.options('reject'))
        self.assertEqual((self.directory / 'hooks').read_text().splitlines(), ['a', 'b', 'c'])
        for name, repo_info in self.repos.items():
            self.assertEqual(self.remote_head(name), heads[name])
            self.assertEqual(self.git(repo_info[0], 'stash', 'list', '--format=%H'), stashes[name])
            self.assertNotIn('recovery', journal.document['repositories'][name])
            if name != 'a':
                for key, locked in self.nix.locked_inputs(repo_info[0]).items():
                    self.assertEqual(locked.rev, heads[key])
        commands = [call.args[0] for call in trace.call_args_list]
        self.assertFalse(any('stash' in args and ('push' in args or 'apply' in args) for args in commands))

    def test_generated_locks_and_incoming_commits_preserve_existing_source_stashes(self):
        self.global_merge_rules()
        a = self.add_repo('a', {})
        b = self.add_repo('b', {'a': 'a'})
        stashes = self.user_stashes(b)
        hook = b / '.git/hooks/pre-commit'
        hook.write_text('#!/bin/sh\ntest -z "$(git stash list --format=%H)"\n')
        hook.chmod(0o755)
        for incoming in (False, True):
            with self.subTest(incoming=incoming):
                if incoming:
                    hook.unlink()
                    seed = self.repos['b'][2]
                    self.git(seed, 'pull', '--ff-only')
                    (seed / 'incoming').write_text('new upstream file\n')
                    self.git(seed, 'add', 'incoming')
                    self.git(seed, 'commit', '-m', 'upstream work')
                    self.git(seed, 'push', 'origin', 'main')
                upstream = self.remote_head('b')
                self.git(a, 'commit', '--allow-empty', '-m', 'advance provider')
                self.assertEqual(self.run_sync(self.options('reject')).document['status'], 'complete')
                self.assertEqual(self.git(b, 'rev-parse', 'HEAD^'), upstream)
                self.assertEqual(self.git(b, 'rev-parse', 'HEAD'), self.remote_head('b'))
                self.assertEqual(self.nix.locked_inputs(b)['a'].rev, self.remote_head('a'))
                self.assertEqual(self.git(b, 'stash', 'list', '--format=%H'), stashes)
                self.assertEqual(self.git(b, 'for-each-ref', 'refs/flurry/'), '')

    def test_success_removes_only_current_run_refs_and_preserves_dirty_state(self):
        a = self.add_repo("a", {})
        (a / "edit.txt").write_text("existing stash\n")
        self.git(a, "stash", "push", "-m", "user stash")
        (a / "edit.txt").write_text("staged\n")
        self.git(a, "add", "edit.txt")
        (a / "edit.txt").write_text("unstaged\n")
        (a / "untracked.txt").write_text("untracked\n")
        self.git(a, "update-ref", "refs/flurry/previous/prepared", "HEAD")
        self.git(a, "update-ref", "refs/custom/keep", "HEAD")
        commands = (
            ("diff", "--cached", "--binary"), ("diff", "--binary"),
            ("stash", "list", "--format=%H"), ("ls-files", "--others", "--exclude-standard"),
            ("reflog", "show", "--format=%H %gs", "HEAD"),
        )
        before = [self.git(a, *args) for args in commands]
        refs_before = self.git(a, "for-each-ref", "--format=%(refname) %(objectname)")
        journal = self.run_sync(self.options("preserve"))
        self.assertEqual(journal.document["status"], "complete")
        self.assertEqual([self.git(a, *args) for args in commands], before)
        self.assertEqual((a / "untracked.txt").read_text(), "untracked\n")
        self.assertEqual(self.git(a, "for-each-ref", "--format=%(refname) %(objectname)"), refs_before)

    def test_success_cleans_refs_for_each_dirty_policy(self):
        a = self.add_repo("a", {})
        options = (
            self.options("reject"),
            SyncOptions("commit", "staged", "staged work", "eval", ()),
            SyncOptions("commit", "all", "all work", "eval", ()),
        )
        for option in options:
            with self.subTest(option=option):
                if option.dirty_mode == "commit":
                    (a / "edit.txt").write_text(option.commit_scope + "\n")
                    self.git(a, "add", "edit.txt")
                journal = self.run_sync(option)
                self.assertEqual(journal.document["status"], "complete")
                self.assertEqual(self.git(a, "for-each-ref", "refs/flurry/"), "")

    def test_cleanup_failure_is_reported_after_publication(self):
        a = self.add_repo("a", {})
        seed = self.repos["a"][2]
        self.git(seed, "commit", "--allow-empty", "-m", "upstream work")
        self.git(seed, "push", "origin", "main")
        with patch.object(self.sync.git, "cleanup", side_effect=FlurryError("cleanup refused")):
            with self.assertRaisesRegex(FlurryError, "cleanup refused.*\\nPublished: a"):
                self.run_sync(self.options("preserve"))
        data = json.loads(next((self.root / ".flurry" / "runs").glob("*/run.json")).read_text())
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["action"], "cleaning:a")
        self.assertEqual(data["repositories"]["a"]["state"], "published")
        self.assertTrue(Path(data["repositories"]["a"]["trial"]).is_dir())
        self.assertEqual(len(self.git(a, "for-each-ref", "--format=%(refname)", "refs/flurry/").splitlines()), 3)

    def test_independent_preparations_overlap_before_any_publication(self):
        self.add_repo("a", {})
        self.add_repo("b", {})
        ready = threading.Barrier(2, timeout=10)
        prepare = self.sync.git.prepare
        finished = set()
        lock = threading.Lock()
        push = self.sync.git.push

        def overlapping_prepare(repo, *args, **kwargs):
            ready.wait()
            item = prepare(repo, *args, **kwargs)
            with lock:
                finished.add(repo.name)
            return item

        def checked_push(*args, **kwargs):
            self.assertEqual(finished, {"a", "b"})
            return push(*args, **kwargs)

        with patch.object(self.sync.git, "prepare", side_effect=overlapping_prepare), patch.object(self.sync.git, "push", side_effect=checked_push):
            journal = self.run_sync(self.options("preserve"))
        self.assertEqual(journal.document["status"], "complete")
        self.assertEqual(set(journal.document["repositories"]), finished)

    def test_linked_worktrees_prepare_serially(self):
        a = self.add_repo("a", {})
        b = self.root / "b"
        self.git(a, "worktree", "add", "-b", "topic", str(b))
        self.git(b, "branch", "--set-upstream-to=origin/main")
        prepare = self.sync.git.prepare
        lock = threading.Lock()
        active = 0
        maximum = 0
        started = []

        def tracked_prepare(repo, *args, **kwargs):
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
                started.append(repo.name)
            try:
                return prepare(repo, *args, **kwargs)
            finally:
                with lock:
                    active -= 1

        with patch.object(self.sync.git, "prepare", side_effect=tracked_prepare):
            self.run_sync(self.options("preserve"))
        self.assertEqual(maximum, 1)
        self.assertEqual(set(started), {"a", "b"})
        self.assertEqual(self.git(a, "for-each-ref", "refs/flurry/"), "")
        self.assertEqual(self.git(b, "for-each-ref", "refs/flurry/"), "")

    def test_preparation_concurrency_is_bounded(self):
        for name in ("a", "b", "c", "d", "e", "f"):
            self.add_repo(name, {})
        ready = threading.Barrier(4, timeout=10)
        prepare = self.sync.git.prepare
        lock = threading.Lock()
        active = 0
        maximum = 0
        started = 0

        def bounded_prepare(*args, **kwargs):
            nonlocal active, maximum, started
            with lock:
                active += 1
                maximum = max(maximum, active)
                started += 1
                initial = started <= 4
            try:
                if initial:
                    ready.wait()
                return prepare(*args, **kwargs)
            finally:
                with lock:
                    active -= 1

        with patch.object(self.sync.git, "prepare", side_effect=bounded_prepare):
            self.run_sync(self.options("preserve"))
        self.assertEqual(maximum, 4)
        self.assertEqual(started, 6)

    def test_preparation_failure_drains_workers_without_promotion_or_publication(self):
        self.add_repo("a", {})
        self.add_repo("b", {})
        before = {name: self.remote_head(name) for name in self.repos}
        ready = threading.Barrier(2, timeout=10)
        failed = threading.Event()
        finished = threading.Event()
        prepare = self.sync.git.prepare

        def failing_prepare(repo, *args, **kwargs):
            ready.wait()
            if repo.name == "a":
                failed.set()
                raise FlurryError("preparation-refused")
            self.assertTrue(failed.wait(timeout=10))
            try:
                return prepare(repo, *args, **kwargs)
            finally:
                finished.set()

        with patch.object(self.sync.git, "prepare", side_effect=failing_prepare), patch.object(self.sync.git, "promote") as promote, patch.object(self.sync.git, "push") as push:
            with self.assertRaisesRegex(FlurryError, "preparation-refused"):
                self.run_sync(self.options("preserve"))
            self.assertTrue(finished.is_set(), "Workers must finish before releasing the workspace")
            promote.assert_not_called()
            push.assert_not_called()
        for name, (repo, _, _) in self.repos.items():
            self.assertEqual(self.remote_head(name), before[name])
            self.assertEqual(self.git(repo, "rev-parse", "HEAD"), before[name])
            self.assertEqual(self.git(repo, "status", "--porcelain"), "")
        journal = next((self.root / ".flurry" / "runs").glob("*/run.json"))
        self.assertEqual(json.loads(journal.read_text())["status"], "failed")

    def test_real_nix_cascade_publishes_locks_preserving_user_edits_and_is_idempotent(self):
        a = self.add_repo("a", {})
        b = self.add_repo("b", {"a": "a"})
        c = self.add_repo("c", {"a": "a", "b": "b"})
        old_b = self.remote_head("b")
        (a / "feature.txt").write_text("committed provider feature\n")
        self.git(a, "add", "feature.txt")
        self.git(a, "commit", "-m", "provider feature")
        (a / "edit.txt").write_text("base\nstaged\n")
        self.git(a, "add", "edit.txt")
        (a / "edit.txt").write_text("base\nstaged\nunstaged\n")
        (a / "untracked.txt").write_text("never publish this\n")
        staged = self.git(a, "diff", "--cached", "--binary")
        unstaged = self.git(a, "diff", "--binary")
        result = self.run_sync(self.options("preserve"))
        self.assertEqual(result.document["status"], "complete")
        repositories = result.document["repositories"]
        self.assertEqual({name for name, entry in repositories.items() if "recovery" in entry}, {"b", "c"})
        self.assertNotEqual(old_b, self.remote_head("b"))
        self.assertEqual(self.nix.locked_inputs(b)["a"].rev, self.remote_head("a"))
        self.assertEqual(self.nix.locked_inputs(c)["a"].rev, self.remote_head("a"))
        self.assertEqual(self.nix.locked_inputs(c)["b"].rev, self.remote_head("b"))
        self.assertEqual(self.git(a, "diff", "--cached", "--binary"), staged)
        self.assertEqual(self.git(a, "diff", "--binary"), unstaged)
        self.assertEqual((a / "untracked.txt").read_text(), "never publish this\n")
        published = self.git(self.repos["a"][1], "ls-tree", "-r", "--name-only", "main")
        self.assertNotIn("untracked.txt", published)
        heads = [self.remote_head(name) for name in ("a", "b", "c")]
        unchanged = self.run_sync(self.options("preserve"))
        for entry in unchanged.document["repositories"].values():
            self.assertNotIn("recovery", entry)
        self.assertEqual(heads, [self.remote_head(name) for name in ("a", "b", "c")])

    def test_checks_none_still_runs_consumer_commit_hook_before_publishing_lock(self):
        a = self.add_repo("a", {})
        b = self.add_repo("b", {"a": "a"})
        old_b = self.remote_head("b")
        (a / "feature").write_text("provider change\n")
        self.git(a, "add", "feature")
        self.git(a, "commit", "-m", "provider change")
        (b / "edit.txt").write_text("private consumer edit\n")
        audit = self.directory / "hook-context"
        hook = b / ".git/hooks/pre-commit"
        hook.write_text('#!/bin/sh\nset -eu\n'
                        f'git rev-parse --show-toplevel > "{audit}"\n'
                        f'git diff --cached --name-only >> "{audit}"\n')
        hook.chmod(0o755)
        options = SyncOptions("preserve", None, None, "none", ())
        self.assertEqual(self.run_sync(options).document["status"], "complete")
        context, paths = audit.read_text().splitlines()
        self.assertNotEqual(Path(context), b)
        self.assertEqual(paths, "flake.lock")
        self.assertNotEqual(old_b, self.remote_head("b"))
        self.assertEqual(self.nix.locked_inputs(b)["a"].rev, self.remote_head("a"))
        self.assertEqual((b / "edit.txt").read_text(), "private consumer edit\n")
        self.assertEqual(self.git(self.repos["b"][1], "show", "main:edit.txt"), "base")

    def test_checks_none_does_not_publish_consumer_rejected_by_commit_hook(self):
        a = self.add_repo("a", {})
        b = self.add_repo("b", {"a": "a"})
        old_b = self.remote_head("b")
        (a / "feature").write_text("provider change\n")
        self.git(a, "add", "feature")
        self.git(a, "commit", "-m", "provider change")
        (b / "edit.txt").write_text("private consumer edit\n")
        audit = self.directory / "hook-rejection"
        hook = b / ".git/hooks/pre-commit"
        hook.write_text('#!/bin/sh\nset -eu\n'
                        f'git diff --cached --name-only > "{audit}"\n'
                        'printf "policy-refused\\n" >&2\nexit 1\n')
        hook.chmod(0o755)
        options = SyncOptions("preserve", None, None, "none", ())
        with self.assertRaisesRegex(FlurryError, "policy-refused"):
            self.run_sync(options)
        self.assertEqual(audit.read_text().strip(), "flake.lock")
        self.assertEqual(self.remote_head("a"), self.git(a, "rev-parse", "HEAD"))
        self.assertEqual(self.remote_head("b"), old_b)
        self.assertEqual(self.git(b, "rev-parse", "HEAD"), old_b)
        self.assertEqual((b / "edit.txt").read_text(), "private consumer edit\n")

    def test_failed_check_reports_and_retains_reproduction_without_publishing(self):
        repo = self.add_repo("a", {})
        before = self.remote_head("a")
        declaration = repo / "flake.nix"
        declaration.write_text('{ outputs = _: throw "check-refused https://token@forge.example/x"; }')
        self.git(repo, "add", "flake.nix")
        self.git(repo, "commit", "-m", "failing check fixture")
        with self.assertRaises(FlurryError) as error:
            self.run_sync(self.options("preserve"))
        reports = [event for event in self.events if event.startswith("Checking: ")]
        self.assertEqual(len(reports), 1)
        command = reports[0].removeprefix("Checking: ")
        tokens = shlex.split(command)
        self.assertEqual(tokens[0], "cd")
        trial = Path(tokens[1])
        self.assertTrue(trial.is_dir(), "Failure must retain the check working directory")
        self.assertNotEqual(trial, repo)
        self.assertEqual(tokens[2:4], ["&&", "nix"])
        self.assertIn(command, str(error.exception))
        journal = next((self.root / ".flurry" / "runs").glob("*/run.json"))
        data = json.loads(journal.read_text())
        self.assertEqual(data["status"], "failed")
        self.assertIn(command, data["detail"])
        self.assertIn("check-refused", data["detail"])
        self.assertNotIn("token@", str(error.exception) + journal.read_text() + reports[0])
        self.assertEqual(self.remote_head("a"), before)

    def test_cli_check_progress_keeps_json_stdout_pure(self):
        self.add_repo("a", {})
        output, errors = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, self.env), contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            result = main(["sync", "--preserve", "--json", "--color=always", "--root", str(self.root)])
        self.assertEqual(result, 0, errors.getvalue())
        self.assertEqual(json.loads(output.getvalue())["status"], "complete")
        self.assertNotIn("Checking:", output.getvalue())
        self.assertIn("Checking: cd ", errors.getvalue())
        self.assertIn("--option accept-flake-config false", errors.getvalue())
        self.assertIn("--option allow-import-from-derivation false", errors.getvalue())
        self.assertIn("flake check --no-write-lock-file --no-build", errors.getvalue())
        self.assertRegex(errors.getvalue(), r"(?m)^Time: \d+\.\d s\.")
        self.assertNotIn("Time:", output.getvalue())
        self.assertNotIn("\x1b", output.getvalue() + errors.getvalue())

    def test_generated_lock_must_not_adopt_a_source_edit_during_promotion_capture(self):
        a = self.add_repo("a", {})
        b = self.add_repo("b", {"a": "a"})
        self.git(a, "commit", "--allow-empty", "-m", "advance the provider")
        old_b = self.remote_head("b")
        capture = self.sync.git._capture
        changed = False

        def concurrent_capture(repo, scratch):
            nonlocal changed
            if repo == b and not changed and self.remote_head("a") == self.git(a, "rev-parse", "HEAD"):
                changed = True
                (b / "edit.txt").write_text("new user work\n")
            return capture(repo, scratch)

        with patch.object(self.sync.git, "_capture", side_effect=concurrent_capture):
            with self.assertRaisesRegex(FlurryError, "Source changed"):
                self.run_sync(self.options("preserve"))
        self.assertTrue(changed)
        self.assertEqual((b / "edit.txt").read_text(), "new user work\n")
        self.assertEqual(self.remote_head("b"), old_b)
        self.assertEqual(self.git(b, "for-each-ref", "refs/flurry/"), "")

    def test_generated_lock_cannot_publish_a_staged_tab_suffixed_path(self):
        a = self.add_repo("a", {})
        b = self.add_repo("b", {"a": "a"})
        path = "note\tflake.lock"
        (b / path).write_text("original\n")
        self.git(b, "add", path)
        self.git(b, "commit", "-m", "tab-suffixed path")
        self.git(b, "push", "origin", "main")
        old_b = self.remote_head("b")
        self.git(a, "commit", "--allow-empty", "-m", "advance the provider")
        update = self.nix.update

        def stage_other_lock(checkout, inputs):
            update(checkout, inputs)
            (checkout / path).write_text("not validated\n")
            self.git(checkout, "add", path)
            (checkout / path).write_text("original\n")

        with patch.object(self.nix, "update", side_effect=stage_other_lock):
            with self.assertRaisesRegex(FlurryError, "outside flake.lock|other than"):
                self.run_sync(self.options("preserve"))
        self.assertEqual(self.remote_head("b"), old_b)

    def test_sentinel_ignored_by_consumer_blocks_before_provider_publication(self):
        a = self.add_repo("a", {})
        b = self.add_repo("b", {"a": "a"})
        (b / ".gitignore").write_text(".flurry-*\n")
        self.git(b, "add", ".gitignore")
        self.git(b, "commit", "-m", "custom ignores")
        self.git(b, "push", "origin", "main")
        old = self.remote_head("a")
        self.git(a, "commit", "--allow-empty", "-m", "not yet published")
        with self.assertRaisesRegex(FlurryError, "sentinel collision"):
            self.run_sync(self.options("preserve"))
        self.assertEqual(self.remote_head("a"), old)

    def test_new_lock_is_git_visible_to_the_validation_gate(self):
        self.add_repo("a", {})
        b = self.add_repo("b", {"a": "a"})
        self.git(b, "rm", "flake.lock")
        self.git(b, "commit", "-m", "defer initial lock")

        class TrackingNix(Nix):
            def check(inner, path, full, *, report):
                if (path / "flake.lock").exists():
                    result = inner.runner.call(["git", "-C", str(path), "ls-files", "--error-unmatch", "flake.lock"], None, None, {}, False)
                    if result.returncode:
                        raise FlurryError("Generated flake.lock must be Git-visible before validation")
                super().check(path, full, report=report)

        gate = TrackingNix(self.runner)
        service = Sync(self.runner, gate, Git(self.runner), self.events.append)
        service.run(load_config(self.root, ()), self.options("preserve"), None)
        self.assertEqual(self.nix.locked_inputs(b)["a"].rev, self.remote_head("a"))

    def test_local_worktree_input_edge_survives_isolated_rehearsal(self):
        a = self.add_repo("a", {})
        b = self.add_repo("b", {"a": "a"})
        declaration = b / "flake.nix"
        declaration.write_text(declaration.read_text().replace(self.origins.joinpath("a.git").as_uri(), a.as_uri()))
        self.git(b, "add", "flake.nix")
        self.nix.update(b, ("a",))
        self.git(b, "add", "flake.lock")
        self.git(b, "commit", "-m", "Use local Git provider")
        previous = self.nix.locked_inputs(b)["a"].rev
        (a / "feature.txt").write_text("new provider commit\n")
        self.git(a, "add", "feature.txt")
        self.git(a, "commit", "-m", "provider feature")
        self.run_sync(self.options("preserve"))
        self.assertNotEqual(previous, self.remote_head("a"))
        self.assertEqual(self.nix.locked_inputs(b)["a"].rev, self.remote_head("a"))

    def test_input_branch_mismatch_fails_before_source_promotion(self):
        a = self.add_repo("a", {})
        self.add_repo("b", {"a": "a"})
        self.git(a, "checkout", "-b", "topic")
        (self.root / "flurry.toml").write_text('[repositories.a]\nrebase_onto = "origin/main"\n')
        before = self.git(a, "rev-parse", "HEAD")
        with self.assertRaisesRegex(FlurryError, "tracks refs/heads/main"):
            self.run_sync(self.options("preserve"))
        self.assertEqual(before, self.git(a, "rev-parse", "HEAD"))
        self.assertEqual(before, self.remote_head("a"))

    def test_stale_consumer_is_refused_before_its_provider_is_published(self):
        a = self.add_repo("a", {})
        b = self.add_repo("b", {"a": "a"})
        seed = self.repos["b"][2]
        published = self.remote_head("a")
        self.git(a, "commit", "--allow-empty", "-m", "provider work")
        self.git(b, "commit", "--allow-empty", "-m", "consumer work")
        self.git(seed, "commit", "--allow-empty", "-m", "independent work")
        moved = self.git(seed, "rev-parse", "HEAD")

        def after_baseline_fetch_of_b(args):
            if args[-1].endswith(":refs/flurry/baseline") and args[2].endswith("/trial-1"):
                self.git(seed, "push", "origin", "main")

        with self.observed(after_command=after_baseline_fetch_of_b):
            with self.assertRaises(FlurryError) as refusal:
                self.run_sync(self.options("preserve"))
        lines = str(refusal.exception).splitlines()
        self.assertTrue(lines[0].startswith(f"b: planned push is not fast-forward: origin/refs/heads/main is at {moved}, "), lines[0])
        self.assertTrue(lines[-2].startswith("Published: none. Not published: a, b. "), lines[-2])
        self.assertEqual(self.remote_head("a"), published)
        self.assertEqual(self.remote_head("b"), moved)

    def test_commit_all_publishes_user_work_before_lock_cascade(self):
        a = self.add_repo("a", {})
        b = self.add_repo("b", {"a": "a"})
        (a / "feature.txt").write_text("new user file\n")
        options = SyncOptions("commit", "all", "User requested work", "eval", ())
        self.run_sync(options)
        self.assertEqual(self.git(a, "status", "--porcelain"), "")
        self.assertIn("feature.txt", self.git(self.repos["a"][1], "ls-tree", "-r", "--name-only", "main"))
        self.assertEqual(self.nix.locked_inputs(b)["a"].rev, self.remote_head("a"))

    def test_rebase_override_does_not_redirect_the_default_push_remote(self):
        a = self.add_repo("a", {})
        self.git(a, "remote", "add", "upstream", self.repos["a"][1].as_uri())
        (self.root / "flurry.toml").write_text('[repositories.a]\nrebase_onto = "upstream/main"\n')
        result = plan_sync(load_config(self.root, ()), self.runner, self.nix, self.options("preserve"))
        self.assertEqual(result.targets[0].remote, "upstream")
        self.assertEqual(result.targets[0].push_remote, "origin")

    def test_rebase_remote_credentials_are_rejected_by_offline_plan(self):
        a = self.add_repo("a", {})
        self.git(a, "remote", "add", "baseline", "https://token@forge.example/team/a.git")
        (self.root / "flurry.toml").write_text('[repositories.a]\nrebase_onto = "baseline/main"\npush_remote = "origin"\n')
        with self.assertRaisesRegex(FlurryError, "Credentials"):
            plan_sync(load_config(self.root, ()), self.runner, self.nix, self.options("preserve"))

    def test_excluded_provider_is_not_pushed_or_advanced(self):
        a = self.add_repo("a", {})
        b = self.add_repo("b", {"a": "a"})
        locked = self.nix.locked_inputs(b)["a"].rev
        (a / "new.txt").write_text("local only\n")
        self.git(a, "add", "new.txt")
        self.git(a, "commit", "-m", "not selected")
        options = SyncOptions("preserve", None, None, "eval", ("a",))
        self.run_sync(options)
        self.assertEqual(self.remote_head("a"), locked)
        self.assertEqual(self.nix.locked_inputs(b)["a"].rev, locked)

    def test_excluded_unborn_checkout_still_protects_its_remote_pin(self):
        a = self.add_repo("a", {})
        b = self.add_repo("b", {"a": "a"})
        locked = self.nix.locked_inputs(b)["a"]
        self.git(a, "checkout", "--orphan", "draft")
        options = SyncOptions("preserve", None, None, "eval", ("a",), ("a",))
        with self.assertRaisesRegex(FlurryError, "excluded provider a"):
            self.run_sync(options)
        self.assertEqual(self.nix.locked_inputs(b)["a"], locked)
        self.assertFalse((self.root / ".flurry" / "runs").exists())

    def test_excluded_configured_source_alias_is_frozen_transitively(self):
        a = self.add_repo("a", {})
        self.add_repo("b", {"a": "a"})
        self.add_repo("c", {"b": "b"})
        canonical = self.repos["a"][1].as_uri()
        fork = self.origins / "fork.git"
        self.runner.run(["git", "clone", "--bare", canonical, str(fork)], None)
        self.git(a, "remote", "set-url", "origin", fork.as_uri())
        (self.root / "flurry.toml").write_text(f'[repositories.a]\nsource = "git+{canonical}"\n')
        seed_a = self.repos["a"][2]
        (seed_a / "feature.txt").write_text("new canonical version\n")
        self.git(seed_a, "add", "feature.txt")
        self.git(seed_a, "commit", "-m", "canonical feature")
        self.git(seed_a, "push", "origin", "main")
        seed_b = self.repos["b"][2]
        self.nix.update(seed_b, ("a",))
        self.git(seed_b, "add", "flake.lock")
        self.git(seed_b, "commit", "-m", "advance transitive frozen provider")
        self.git(seed_b, "push", "origin", "main")
        original_a = self.git(a, "rev-parse", "HEAD")
        original_c = self.remote_head("c")
        with self.assertRaisesRegex(FlurryError, "excluded provider boundary"):
            self.run_sync(SyncOptions("preserve", None, None, "eval", ("a",)))
        self.assertEqual(original_a, self.git(a, "rev-parse", "HEAD"))
        self.assertEqual(original_c, self.remote_head("c"))

    def test_dirty_lock_is_rejected_without_publishing_anything(self):
        a = self.add_repo("a", {})
        b = self.add_repo("b", {"a": "a"})
        before = {name: self.remote_head(name) for name in ("a", "b")}
        (b / "flake.lock").write_text((b / "flake.lock").read_text() + "\n")
        with self.assertRaisesRegex(FlurryError, "pre-existing flake"):
            self.run_sync(self.options("preserve"))
        self.assertEqual(before, {name: self.remote_head(name) for name in before})

    def test_rebase_conflict_is_rehearsed_before_any_push(self):
        a = self.add_repo("a", {})
        b = self.add_repo("b", {"a": "a"})
        (a / "edit.txt").write_text("local conflicting commit\n")
        self.git(a, "add", "edit.txt")
        self.git(a, "commit", "-m", "local")
        seed = self.repos["a"][2]
        (seed / "edit.txt").write_text("remote conflicting commit\n")
        self.git(seed, "add", "edit.txt")
        self.git(seed, "commit", "-m", "remote")
        self.git(seed, "push", "origin", "main")
        heads = {name: self.git(self.repos[name][0], "rev-parse", "HEAD") for name in ("a", "b")}
        remote_b = self.remote_head("b")
        with self.assertRaisesRegex(FlurryError, "Rebase rehearsal failed"):
            self.run_sync(self.options("preserve"))
        self.assertEqual(heads, {name: self.git(self.repos[name][0], "rev-parse", "HEAD") for name in heads})
        self.assertEqual(remote_b, self.remote_head("b"))

    def test_push_failure_retains_journal_and_resume_revalidates(self):
        a = self.add_repo("a", {})
        self.add_repo("b", {"a": "a"})
        hook = self.repos["b"][1] / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        (a / "feature.txt").write_text("provider feature\n")
        self.git(a, "add", "feature.txt")
        self.git(a, "commit", "-m", "feature")
        with self.assertRaisesRegex(FlurryError, "Published: a"):
            self.run_sync(self.options("preserve"))
        journals = list((self.root / ".flurry" / "runs").glob("*/run.json"))
        self.assertEqual(len(journals), 1)
        data = json.loads(journals[0].read_text())
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["repositories"]["a"]["state"], "published")
        retained = {}
        for name, (repo, _, _) in self.repos.items():
            refs = self.git(repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/flurry/")
            self.assertEqual(len(refs.splitlines()), 3 if name == "b" else 0)
            retained[name] = refs
        hook.unlink()
        resumed = self.sync.resume(load_config(self.root, ()), data["id"])
        self.assertEqual(resumed.document["status"], "complete")
        for name, (repo, _, _) in self.repos.items():
            self.assertEqual(self.git(repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/flurry/"), retained[name])
        self.assertEqual(self.nix.locked_inputs(self.repos["b"][0])["a"].rev, self.remote_head("a"))

    def test_new_repository_after_failure_is_not_silently_enrolled_by_resume(self):
        a = self.add_repo("a", {})
        hook = self.repos["a"][1] / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        (a / "feature.txt").write_text("provider feature\n")
        self.git(a, "add", "feature.txt")
        self.git(a, "commit", "-m", "feature")
        with self.assertRaises(FlurryError):
            self.run_sync(self.options("preserve"))
        journal = next((self.root / ".flurry" / "runs").glob("*/run.json"))
        data = json.loads(journal.read_text())
        new = self.add_repo("new", {})
        original = self.remote_head("new")
        (new / "feature.txt").write_text("not authorized by the old run\n")
        self.git(new, "add", "feature.txt")
        self.git(new, "commit", "-m", "new work")
        hook.unlink()
        with self.assertRaisesRegex(FlurryError, "inventory changed"):
            self.sync.resume(load_config(self.root, ()), data["id"])
        self.assertEqual(original, self.remote_head("new"))

    def test_preserved_edit_after_failure_blocks_resume(self):
        a = self.add_repo("a", {})
        hook = self.repos["a"][1] / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        (a / "new.txt").write_text("committed\n")
        self.git(a, "add", "new.txt")
        self.git(a, "commit", "-m", "new")
        with self.assertRaises(FlurryError):
            self.run_sync(self.options("preserve"))
        journal = next((self.root / ".flurry" / "runs").glob("*/run.json"))
        (a / "edit.txt").write_text("concurrent user change\n")
        with self.assertRaisesRegex(FlurryError, "checkout changed"):
            self.sync.resume(load_config(self.root, ()), json.loads(journal.read_text())["id"])
