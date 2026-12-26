from __future__ import annotations

import json
import os
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Lock
from typing import Callable

from .clean import CleanCheckout, Context, clean_checkout, config_values, physical_file, settings
from .git import Git, Prepared, Recovery
from .input_updates import InputTarget, InputUpdate, SkippedInput, select_input_updates
from .nix import Input, LockedRevision, LockGraph, Nix
from .process import FlurryError, Runner, error_context, printable, redact, remote_head, shown_url
from .source import Source, is_full_revision, parse_source
from .state import Journal, config_digest, full_checkpoint, matches_checkpoint, load_journal, workspace_lock
from .workspace import Config, Edge, Repository, WorkspaceGraph, build_graph, discover, provider_identities


MAX_PREPARATIONS = 4
FLAKE_FILES = (":(top,literal)flake.nix", ":(top,literal)flake.lock")
LISTED_CHANGES = 20


@dataclass(frozen=True)
class SyncOptions:
    dirty_mode: str
    commit_scope: str | None
    message: str | None
    check_mode: str
    excludes: tuple[str, ...]
    update_inputs: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "dirty_mode": self.dirty_mode, "commit_scope": self.commit_scope,
            "message": self.message, "check_mode": self.check_mode,
            "excludes": list(self.excludes), "update_inputs": list(self.update_inputs),
        }


@dataclass(frozen=True)
class Target:
    repository: Repository
    remote: str
    baseline: str
    push_remote: str
    push_ref: str
    push_url: str
    repository_id: str
    baseline_url: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.repository.name, "path": os.fspath(self.repository.path),
            "branch": self.repository.branch, "rebase": f"{self.remote}/{self.baseline}",
            "push_remote": self.push_remote, "push_ref": self.push_ref,
            "head": self.repository.head,
        }


@dataclass(frozen=True)
class InventoryEntry:
    name: str
    path: str
    branch: str | None
    excluded: bool
    identities: tuple[str, ...]
    storage: str

    def to_dict(self) -> dict[str, object]:
        return {"name": self.name, "path": self.path, "branch": self.branch,
                "excluded": self.excluded, "identities": list(self.identities), "storage": self.storage}

    @classmethod
    def from_dict(cls, value: object) -> InventoryEntry:
        malformed = FlurryError(f"Malformed run inventory entry: {value!r}")
        if not isinstance(value, dict) or not all(isinstance(value.get(key), str) for key in ("name", "path", "storage")):
            raise malformed
        branch, excluded, identities = (value.get(key) for key in ("branch", "excluded", "identities"))
        if (branch is not None and not isinstance(branch, str)) or type(excluded) is not bool or not isinstance(identities, list) or not all(isinstance(item, str) for item in identities):
            raise malformed
        return cls(value["name"], value["path"], branch, excluded, tuple(identities), value["storage"])


def inventory(repositories: tuple[Repository, ...]) -> tuple[InventoryEntry, ...]:
    return tuple(InventoryEntry(repo.name, os.fspath(repo.settings.path), repo.branch, repo.excluded,
                                tuple(sorted(provider_identities(repo))), os.fspath(repo.common_dir))
                 for repo in sorted(repositories, key=lambda item: item.name))


def inventory_changes(before: tuple[InventoryEntry, ...], after: tuple[InventoryEntry, ...]) -> str:
    """Which repositories were added, removed or changed between two inventories."""
    old, new = ({entry.name: entry for entry in entries} for entries in (before, after))
    parts = [f"{label}: {', '.join(sorted(names))}"
             for label, names in (("added", new.keys() - old.keys()), ("removed", old.keys() - new.keys())) if names]
    for name in sorted(old.keys() & new.keys()):
        fields = [key for key, value in old[name].to_dict().items() if value != new[name].to_dict()[key]]
        if fields:
            parts.append(f"{name}: " + ", ".join(f"{key} {old[name].to_dict()[key]!r} -> {new[name].to_dict()[key]!r}" for key in fields))
    return "; ".join(parts)


@dataclass(frozen=True)
class SyncPlan:
    graph: WorkspaceGraph
    targets: tuple[Target, ...]
    options: SyncOptions
    repositories: tuple[Repository, ...]
    input_updates: tuple[InputUpdate, ...]
    input_update_skips: tuple[SkippedInput, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "provisional": True, "notice": "Offline plan: no remotes have been fetched or push access established.",
            "options": self.options.to_dict(),
            "order": [target.repository.name for target in self.targets],
            "repositories": [target.to_dict() for target in self.targets],
            "edges": [{"provider": edge.provider.name, "consumer": edge.consumer.name,
                       "input": edge.input.name} for edge in self.graph.edges],
            "input_updates": [update.to_dict() for update in self.input_updates],
        } | ({"input_update_skips": [skip.to_dict() for skip in self.input_update_skips]}
             if "*" in self.options.update_inputs else {})

    def current_pins(self, nix: Nix) -> dict[InputTarget, LockedRevision | None]:
        selected = {target for update in self.input_updates for target in update.inputs}
        selected.update(InputTarget(edge.consumer.name, edge.input.name) for edge in self.graph.edges
                        if not edge.consumer.excluded and not edge.provider.excluded and not edge.input.fixed)
        result = {}
        for target in self.targets:
            repo = target.repository
            names = sorted(item.name for item in selected if item.repository == repo.name)
            if names:
                current = nix.locked_revisions(repo.path)
                result.update((InputTarget(repo.name, name), current.get(name)) for name in names)
        return result


def target_for(repo: Repository, runner: Runner, config: bytes | None = None) -> Target:
    with error_context(repo.name):
        if repo.branch is None:
            raise FlurryError(f"detached HEAD in {repo.path}; check out a branch before sync")
        if repo.origin is None:
            raise FlurryError(f"no 'origin' remote in {repo.path}; Flurry identifies a repository by its origin")
        with error_context("origin"):
            source = parse_source(repo.origin, repo.path)
        if source is None or source.clone_url is None:
            raise FlurryError(f"origin {shown_url(repo.origin)!r} is not a Git source Flurry can identify")
        if repo.settings.source is not None and repo.settings.source.repository_id != source.repository_id:
            raise FlurryError(f"configured source {repo.settings.source.repository_id} differs from origin {source.repository_id}; refusing ambiguous publication")
        upstream = repo.settings.rebase_onto or repo.upstream
        if upstream is None:
            raise FlurryError(f"branch {repo.branch} has no upstream; set one (git branch --set-upstream-to=REMOTE/BRANCH) or configure rebase_onto")
        upstream = upstream.removeprefix("refs/remotes/")
        if "/" not in upstream:
            raise FlurryError(f"rebase_onto must name a remote branch as REMOTE/BRANCH, got {shown_url(upstream)!r}")
        remote, branch = upstream.split("/", 1)
        if not remote or not branch:
            raise FlurryError(f"invalid rebase remote/branch {shown_url(upstream)!r}")
        baseline_url = repo.origin if remote == "origin" else runner.git_text(repo.path, "remote", "get-url", remote)
        with error_context(f"rebase remote {remote}"):
            if parse_source(baseline_url, repo.path) is None:
                raise FlurryError(f"{shown_url(baseline_url)!r} is not a Git source Flurry can identify")
        values = settings(config_values(repo.path, runner) if config is None else config)
        push_remote = (repo.settings.push_remote or values.get(f"branch.{repo.branch}.pushremote") or values.get("remote.pushdefault")
                       or values.get(f"branch.{repo.branch}.remote") or remote)
        push_ref = repo.settings.push_ref or f"refs/heads/{repo.branch}"
        if not push_ref.startswith("refs/heads/"):
            raise FlurryError(f"push_ref must be a full refs/heads/ branch, got {shown_url(push_ref)!r}")
        runner.check_branch(repo.path, push_ref)
        # Git gives a remote no name with these characters; a URL in this place would be echoed in plans and journals.
        if not push_remote or ":" in push_remote or any(char.isspace() or not char.isprintable() for char in push_remote):
            raise FlurryError(f"the push remote must be the name of a configured remote, not {shown_url(push_remote)!r}")
        urls = runner.git_text(repo.path, "remote", "get-url", "--push", "--all", push_remote).splitlines()
        if len(urls) != 1:
            raise FlurryError(f"exactly one push URL is required for remote {push_remote}, found {len(urls)}: {', '.join(map(shown_url, urls)) or 'none'}")
        with error_context(f"push remote {push_remote}"):
            push_source = parse_source(urls[0], repo.path)
        if push_source is None or push_source.repository_id != source.repository_id:
            pushed = "an unsupported source" if push_source is None else push_source.repository_id
            raise FlurryError(f"push URL of remote {push_remote} names {pushed}, but origin is {source.repository_id}; publication mapping is ambiguous")
        runner.check_branch(repo.path, f"refs/heads/{branch}")
        return Target(repo, remote, f"refs/heads/{branch}", push_remote, push_ref, urls[0], source.repository_id, baseline_url)


def _listed(raw: bytes) -> str:
    return ", ".join(os.fsdecode(name) for name in raw.split(b"\0") if name)


def _excerpt(text: str) -> str:
    lines = text.splitlines()
    shown = lines[:LISTED_CHANGES]
    return "\n".join(shown + ([f"... and {len(lines) - len(shown)} more"] if len(lines) > len(shown) else []))


def validate_dirty_policy(repository: Repository, runner: Runner, options: SyncOptions) -> None:
    path = repository.path
    if options.dirty_mode == "reject":
        changes = runner.git(path, "--no-optional-locks", "status", "--porcelain=v1", "--untracked-files=all").decode(errors="replace").rstrip("\n")
        if changes:
            raise FlurryError(f"{repository.name}: Dirty source rejected; choose --preserve or an explicit --commit scope. Changes in {path}:\n{_excerpt(changes)}")
        return
    if options.dirty_mode == "commit" and options.commit_scope == "all":
        return
    diff_options = ("diff", "--name-only", "--no-renames", "--no-ext-diff", "--no-textconv", "-z")
    retained = runner.git(path, "--no-optional-locks", *diff_options, "--", *FLAKE_FILES)
    retained = retained or runner.git(path, "--no-optional-locks", "ls-files", "--others", "--exclude-standard", "-z", "--", *FLAKE_FILES)
    if options.dirty_mode == "preserve":
        retained = retained or runner.git(path, "--no-optional-locks", *diff_options, "--cached", "HEAD", "--", *FLAKE_FILES)
    if retained:
        if options.dirty_mode == "preserve":
            raise FlurryError(f"{repository.name}: preserve mode cannot publish locks over pre-existing flake.nix/flake.lock edits ({_listed(retained)} in {path}); commit or reconcile those files first")
        raise FlurryError(f"{repository.name}: --commit staged leaves pre-existing flake.nix/flake.lock edits outside the commit ({_listed(retained)} in {path}); stage or reconcile those files first")


def plan_sync(config: Config, runner: Runner, nix: Nix, options: SyncOptions, *, witnesses: dict[str, CleanCheckout] | None = None) -> SyncPlan:
    declarations: dict[Path, tuple[Input, ...]] = {}
    contexts: dict[Path, Context] = {}
    repositories = discover(config, runner, declarations=declarations, nix=nix, contexts=contexts if witnesses is not None else None)
    graph = build_graph(repositories, nix, declarations=declarations)
    configs = {repo.name: context.config if (context := contexts.get(repo.path)) else config_values(repo.path, runner)
               for repo in graph.order if not repo.excluded}
    targets = tuple(target_for(repo, runner, configs[repo.name]) for repo in graph.order if not repo.excluded)
    if not targets:
        excluded = ", ".join(repo.name for repo in repositories if repo.excluded) or "none"
        raise FlurryError(f"No selected repositories to synchronize in {config.root} (excluded: {excluded})")
    if options.dirty_mode not in ("reject", "preserve", "commit"):
        raise FlurryError(f"Invalid dirty-state policy: {options.dirty_mode!r}")
    if options.dirty_mode == "commit" and (options.commit_scope not in ("staged", "all") or not options.message):
        raise FlurryError("Committing existing edits requires an explicit staged/all scope (--commit) and a message (--message)")
    if options.check_mode not in ("none", "eval", "full"):
        raise FlurryError(f"Invalid check mode: {options.check_mode!r}")
    for target in targets:
        repo = target.repository
        if witnesses is not None and (context := contexts.get(repo.path)) is not None:
            if not context.config_matches(runner):
                raise FlurryError(f"{repo.name}: Git configuration of {repo.path} changed during target resolution")
            witness = clean_checkout(repo.path, runner, context=context, observed=repo.checkout_refs)
            if witness is not None:
                witnesses[repo.name] = witness
                continue
        validate_dirty_policy(repo, runner, options)
    selection = select_input_updates(options.update_inputs, graph, declarations)
    return SyncPlan(graph, targets, options, repositories, selection.updates, selection.skipped)


def default_branch(runner: Runner, edge: Edge) -> str:
    """The branch that HEAD of the input's repository names, read where Git reads the input from."""
    source = edge.input.source
    if source is None or source.clone_url is None:
        raise FlurryError(f"{edge.consumer.name}.{edge.input.name}: cannot resolve a default branch for a non-Git source")
    text = runner.git_text(edge.provider.path, "ls-remote", "--symref", source.clone_url, "HEAD")
    refs = [line.split()[1] for line in text.splitlines() if line.startswith("ref: ") and line.endswith("\tHEAD")]
    if len(refs) != 1 or not refs[0].startswith("refs/heads/"):
        raise FlurryError(redact(f"{edge.consumer.name}.{edge.input.name}: cannot resolve the default branch of {source.repository_id} "
                                 f"(HEAD of {source.clone_url} names {', '.join(refs) or 'no branch'}); declare an explicit ref for this input"))
    return refs[0]


def validate_edges(graph: WorkspaceGraph, targets: dict[str, Target], runner: Runner) -> None:
    defaults: dict[tuple[Path, str | None], str] = {}
    for edge in graph.edges:
        if edge.consumer.excluded or edge.provider.excluded or edge.input.source is None or edge.input.fixed:
            continue
        source = edge.input.source
        target = targets[edge.provider.name]
        if source.ref is None:
            key = (edge.provider.path, source.clone_url)
            if key not in defaults:
                defaults[key] = default_branch(runner, edge)
            expected = defaults[key]
        else:
            expected = f"refs/heads/{source.ref.removeprefix('refs/heads/')}"
        if expected != target.push_ref:
            raise FlurryError(f"{edge.consumer.name}.{edge.input.name} tracks {expected}, but {edge.provider.name} would push {target.push_ref} "
                              f"to {target.push_remote}; check out the tracked branch, set push_ref, or pin the input's ref")


@dataclass(frozen=True)
class FrozenLock:
    graph: LockGraph | None
    pins: dict[str, str]

    def matches(self, other: FrozenLock) -> bool:
        if set(self.pins.values()) != set(other.pins.values()):
            return False
        if not self.pins:
            return True
        left, right = self.graph, other.graph
        if left is None or right is None:
            raise FlurryError("Frozen pins are missing their lock graph")
        pending = [(left.root, right.root)]
        seen: set[tuple[str, str]] = set()
        # New or removed aliases may retain the same pins; existing paths cannot switch pins.
        while pending:
            pair = pending.pop()
            if pair in seen:
                continue
            seen.add(pair)
            a, b = pair
            if self.pins.get(a) != other.pins.get(b):
                return False
            old, new = left.children(a), right.children(b)
            pending.extend((old[name], new[name]) for name in old.keys() & new.keys())
        return True


def frozen_lock(path: Path, identities: set[str]) -> FrozenLock:
    lock = path / "flake.lock"
    if not lock.exists():
        return FrozenLock(None, {})
    graph = LockGraph.read(lock)
    pins: dict[str, str] = {}
    for key, node in graph.nodes.items():
        if not isinstance(node, dict) or "locked" not in node:
            continue
        locked = node["locked"]
        if not isinstance(locked, dict):
            raise FlurryError(f"Invalid locked source at node {key}: {lock}")
        with error_context(f"{lock}: lock node {key}"):
            source = parse_source(locked, path)
        if source is not None and source.repository_id in identities:
            pins[key] = json.dumps(locked, sort_keys=True)
    return FrozenLock(graph, pins)


@dataclass(frozen=True)
class InputChange:
    name: str
    before: LockedRevision | None
    after: LockedRevision

    def to_dict(self) -> dict[str, object]:
        return {"input": self.name, "before": self.before.to_dict() if self.before else None, "after": self.after.to_dict()}

    @classmethod
    def from_record(cls, value: object) -> InputChange:
        if not isinstance(value, dict) or not isinstance(value.get("input"), str) or "before" not in value:
            raise FlurryError("Malformed input change in run journal")
        before = value["before"]
        return cls(value["input"], LockedRevision.from_record(before) if before is not None else None,
                   LockedRevision.from_record(value.get("after")))


@dataclass(frozen=True)
class ResumeGuard:
    configuration: str
    checkpoints: tuple[tuple[Path, str], ...]
    inventory: tuple[InventoryEntry, ...]
    input_pins: dict[str, object] | None
    pending_changes: dict[str, tuple[InputChange, ...]]


@dataclass
class _Run:
    """What one synchronization has done so far; shared by its steps."""
    options: SyncOptions
    journal: Journal
    targets: dict[str, Target]
    prepared: dict[str, Prepared] = field(default_factory=dict)
    recoveries: dict[str, Recovery] = field(default_factory=dict)
    published: list[str] = field(default_factory=list)


class Sync:
    def __init__(self, runner: Runner, nix: Nix, git: Git, report: Callable[[str], None]):
        self.runner = runner
        self.nix = nix
        self.git = git
        self.report = report

    def run(self, config: Config, options: SyncOptions, guard: ResumeGuard | None) -> Journal:
        with workspace_lock(config.root, self.runner):
            if guard is not None:
                if config_digest(config.root) != guard.configuration:
                    raise FlurryError(f"Configuration (flurry.toml, flurry.local.toml in {config.root}) changed before resume acquired the workspace lock")
                for path, expected in guard.checkpoints:
                    if not matches_checkpoint(path, self.runner, expected):
                        raise FlurryError(f"{path.name}: checkout changed before resume ({path}); refusing automatic retry")
            witnesses: dict[str, CleanCheckout] = {}
            plan = plan_sync(config, self.runner, self.nix, options, witnesses=witnesses)
            selected_inventory = inventory(plan.repositories)
            if guard is not None and selected_inventory != guard.inventory:
                raise FlurryError("Workspace inventory changed since the interrupted run; review a new plan. "
                                  + inventory_changes(guard.inventory, selected_inventory))
            journal = Journal(config.root, options.to_dict())
            journal.document["inventory"] = [entry.to_dict() for entry in selected_inventory]
            journal.save()
            run = _Run(options, journal, {target.repository.name: target for target in plan.targets})
            try:
                self._synchronize(config, plan, witnesses, selected_inventory, guard, run)
                journal.action("complete")
                journal.finish("complete", "All selected repositories and generated locks published; current-run recovery refs removed")
            except BaseException as error:
                detail = redact(str(error))
                journal.finish("failed", detail)
                done = ", ".join(run.published) or "none"
                if isinstance(error, (KeyboardInterrupt, SystemExit)):
                    self.report(f"Interrupted. Published: {done}. Run: {journal.path}")
                    raise
                pending = ", ".join(name for name in run.targets if name not in run.published) or "none"
                raise FlurryError(f"{detail}\nPublished: {done}. Not published: {pending}. Run journal/recovery data: {journal.path}\n"
                                  "No published history was rolled back.") from error

            # A trial removal error must not make verified publication resumable.
            for item in run.prepared.values():
                try:
                    shutil.rmtree(item.trial)
                except (OSError, RecursionError) as error:
                    warning = f"Warning: publication complete, but trial cleanup failed for {item.trial}: {error}"
                    self.report(printable(redact(warning)))
            return journal

    def _synchronize(self, config: Config, plan: SyncPlan, witnesses: dict[str, CleanCheckout],
                     selected_inventory: tuple[InventoryEntry, ...], guard: ResumeGuard | None, run: _Run) -> None:
        options, journal, targets = run.options, run.journal, run.targets

        for target in plan.targets:
            repo = target.repository
            pending = guard.pending_changes.get(repo.name, ()) if guard is not None else ()
            journal.repository(repo.name, {
                "path": os.fspath(repo.path), "state": "original",
                "checkpoint": witnesses[repo.name].checkpoint if repo.name in witnesses else full_checkpoint(repo.path, self.runner),
                "push_ref": target.push_ref, "push_remote": target.push_remote,
            } | ({"pending_input_changes": [change.to_dict() for change in pending]} if pending else {}))
        validate_edges(plan.graph, targets, self.runner)
        prepared = run.prepared = self._prepare_all(plan.targets, options, journal, witnesses)
        declarations: dict[Path, tuple[Input, ...]] = {}
        trial_repositories, graph = self._rehearsed_graph(config, plan, witnesses, prepared, selected_inventory, declarations)
        # Asked again: a default branch may have moved while the rehearsals ran.
        validate_edges(graph, targets, self.runner)
        selection = select_input_updates(options.update_inputs, graph, declarations)
        for name, item in prepared.items():
            with error_context(name):
                self.git.verify(item)
        for skip in selection.skipped:
            self.report(str(skip))
        revisions = self._resolve_input_revisions(selection.updates, prepared, journal, guard.input_pins if guard is not None else None)
        active_ids = {identity for repo in trial_repositories if not repo.excluded for identity in provider_identities(repo)}
        frozen_ids = {identity for repo in trial_repositories if repo.excluded for identity in provider_identities(repo)} - active_ids
        for repo in graph.order:
            if repo.excluded:
                continue
            name = repo.name
            edges = [edge for edge in graph.edges if edge.consumer.name == name and not edge.provider.excluded and not edge.input.fixed]
            pins = {target.name: (source, revisions[update.journal_key] if update.provider is None else prepared[update.provider].head)
                    for update in selection.updates for target, source in update.inputs.items() if target.repository == name}
            continuing = guard.pending_changes.get(name, ()) if guard is not None else ()
            with error_context(name):
                changes = self._update_lock(run, name, edges, pins, frozen_ids, continuing)
                self._publish(run, name, changes)
        for name, recovery in run.recoveries.items():
            journal.action(f"cleaning:{name}")
            with error_context(name):
                self.git.cleanup(recovery)
            journal.repository(name, {"recovery_refs_cleaned": True})

    def _rehearsed_graph(self, config: Config, plan: SyncPlan, witnesses: dict[str, CleanCheckout], prepared: dict[str, Prepared],
                         selected_inventory: tuple[InventoryEntry, ...],
                         declarations: dict[Path, tuple[Input, ...]]) -> tuple[tuple[Repository, ...], WorkspaceGraph]:
        """The workspace as the rehearsals left it: the same repositories, their declarations read from the trials."""
        proven = {repo.path: repo for repo in plan.repositories if repo.name in witnesses} if all(
            item.clean_trial is not None for item in prepared.values()) else {}
        current = discover(config, self.runner, verified=proven, nix=self.nix, declarations=declarations,
                           declaration_roots={item.repo: item.trial for item in prepared.values()})
        if inventory(current) != selected_inventory:
            raise FlurryError("Workspace inventory changed during rehearsal; refusing publication. "
                              + inventory_changes(selected_inventory, inventory(current)))
        trial_repositories = tuple(
            replace(repo, path=prepared[repo.name].trial, head=prepared[repo.name].head)
            if repo.name in prepared else repo
            for repo in current
        )
        return trial_repositories, build_graph(trial_repositories, self.nix, declarations=declarations)

    def _update_lock(self, run: _Run, name: str, edges: list[Edge], pins: dict[str, tuple[Source, str]],
                     frozen_ids: set[str], continuing: tuple[InputChange, ...]) -> tuple[InputChange, ...]:
        """Refresh the inputs this repository takes from published providers, then validate the result."""
        options, journal, item = run.options, run.journal, run.prepared[name]
        journal.action(f"locking:{name}")
        lock = item.trial / "flake.lock"
        lock_state = physical_file(lock)
        if lock_state != item.lock_state:
            raise FlurryError(f"{name}: trial flake.lock changed before lock generation: {lock}")
        before = frozen_lock(item.trial, frozen_ids)
        names = tuple(dict.fromkeys([edge.input.name for edge in edges] + list(pins)))
        if names:
            self.report(f"Updating {name}: {', '.join(names)}")
            with error_context(f"updating flake.lock inputs {', '.join(names)}"):
                if pins:
                    overrides = {key: source.at_revision(revision) for key, (source, revision) in pins.items()}
                    self.nix.update(item.trial, names, overrides=overrides)
                    if lock_state[0] == b"missing":
                        self.git.expose_new_lock(item)
                else:
                    self.nix.update(item.trial, names)
            item.lock_state = physical_file(lock)
            actual = self.nix.locked_inputs(item.trial)
            for edge in edges:
                locked = actual.get(edge.input.name)
                provider = run.prepared[edge.provider.name]
                if locked is None or locked.rev != provider.head or locked.repository_id != edge.input.source.repository_id:
                    observed = "missing" if locked is None else f"{locked.rev} of {locked.repository_id}"
                    raise FlurryError(f"{name}.{edge.input.name}: expected published {provider.head} of {edge.provider.name}, observed {observed} in {lock}; refusing a stale/misdirected lock")
            for key, (source, revision) in pins.items():
                locked = actual.get(key)
                if (locked is None or locked.rev != revision or locked.repository_id != source.repository_id
                        or locked.directory != source.directory or locked.flake != source.flake):
                    raise FlurryError(f"{name}.{key}: did not lock {source.url} at expected revision {revision}; observed {locked} in {lock}")
        after = frozen_lock(item.trial, frozen_ids)
        if not before.matches(after):
            raise FlurryError(f"{name}: lock update crossed an excluded provider boundary: {lock} would repin an input supplied by "
                              f"an excluded checkout ({', '.join(sorted(frozen_ids))})")
        if options.check_mode != "none" and (item.trial / "flake.nix").is_file():
            journal.action(f"checking:{name}")
            if pins:
                self.nix.check(item.trial, options.check_mode == "full", report=self.report, require_lock=True)
            else:
                self.nix.check(item.trial, options.check_mode == "full", report=self.report)
        if (not names and not continuing) or after.graph is None:
            return ()
        old = before.graph.git_revisions() if before.graph is not None else {}
        for change in continuing:
            # Local promotion can have succeeded even though the previous push failed.
            if change.name in old and old[change.name].revision == change.after.revision:
                if change.before is None:
                    del old[change.name]
                else:
                    old[change.name] = change.before
        return tuple(InputChange(key, old.get(key), pin) for key, pin in sorted(after.graph.git_revisions().items())
                     if key not in old or old[key].revision != pin.revision)

    def _publish(self, run: _Run, name: str, changes: tuple[InputChange, ...]) -> None:
        """Commit the validated lock, bring the source checkout to the prepared commit, push and verify."""
        journal, target, item = run.journal, run.targets[name], run.prepared[name]
        serialized = [change.to_dict() for change in changes]
        if serialized:
            journal.repository(name, {"pending_input_changes": serialized})
        with error_context("committing flake.lock"):
            self.git.commit_lock(item)
        self._check_push_base(target, item)
        if self.git.requires_promotion(item):
            def before_source_write() -> None:
                journal.repository(name, {"head": item.head}, action=f"promoting:{name}")

            recovery = self.git.promote(item, journal.run_id, before_source_write=before_source_write)
            run.recoveries[name] = recovery
            journal.repository(name, {
                "state": "promoted", "checkpoint": full_checkpoint(target.repository.path, self.runner),
                "recovery": {"stash_ref": recovery.stash_ref, "remaining_ref": recovery.remaining_ref,
                             "prepared_ref": recovery.prepared_ref,
                             "original_head": item.original.head, "marker": item.marker,
                             "phase": recovery.phase},
            })
        journal.action(f"pushing:{name}")
        self.report(f"Publishing {name} -> {target.push_remote}/{target.push_ref}")
        self.git.verify_trial(item)
        last_check = None
        if isinstance(item.original, CleanCheckout):
            last_check = lambda: self.git.verify(item)
        else:
            if name in run.recoveries:
                self.git.verify_promoted(run.recoveries[name])
            else:
                self.git.verify(item)
            urls = self.runner.git_text(item.repo, 'remote', 'get-url', '--push', '--all', target.push_remote).splitlines()
            if urls != [target.push_url]:
                raise FlurryError(f"{name}: push URL of remote {target.push_remote} changed during rehearsal: "
                                  f"planned {shown_url(target.push_url)}, now {', '.join(map(shown_url, urls)) or 'none'}")
        with error_context(f"publishing to {target.push_remote}/{target.push_ref}"):
            self.git.push(target.repository.path, target.push_remote, target.push_ref, item.head,
                          push_url=target.push_url, verify_source=last_check)
        run.published.append(name)
        # Source push hooks may have edited the checkout: the checkpoint records what is there now.
        checkpoint = (item.original.checkpoint if isinstance(item.original, CleanCheckout) and item.original.matches(target.repository.path, self.runner)
                      else full_checkpoint(target.repository.path, self.runner))
        journal.repository(name, {"state": "published", "checkpoint": checkpoint, "input_changes": serialized}
                           | ({"pending_input_changes": []} if serialized else {}))
        for change in changes:
            self.report(f"Published pin {name}.{change.name}: {change.before or 'not locked'} → {change.after}")

    def _resolve_input_revisions(self, updates: tuple[InputUpdate, ...], prepared: dict[str, Prepared],
                                 journal: Journal, previous: dict[str, object] | None) -> dict[str, str]:
        external = {update.journal_key: update for update in updates if update.provider is None}
        if previous is not None and previous.keys() != external.keys():
            raise FlurryError(f"External input selection changed since resolution (then: {', '.join(sorted(previous)) or 'none'}; "
                              f"now: {', '.join(sorted(external)) or 'none'}); review a new plan")
        if not updates:
            return {}
        journal.action("resolving-inputs")
        revisions: dict[str, str] = {}
        records: dict[str, object] = {}
        for key, update in external.items():
            if previous is None:
                representative = next(iter(update.inputs)).repository
                with error_context(f"--update-input {update.label}"):
                    revision = self.nix.resolve_revision(prepared[representative].trial, update.source)
            else:
                saved = previous[key]
                revision = saved.get("revision") if isinstance(saved, dict) else None
                if not is_full_revision(revision) or saved != update.pin_record(revision):
                    raise FlurryError(f"--update-input {update.label}: the pin resolved by the interrupted run is invalid or its source changed "
                                      f"(saved {saved!r}, declared {update.source.url}); review a new plan")
            revisions[key] = revision
            records[key] = update.pin_record(revision)
            self.report(f"Pinning {update.label} to {revision}: {', '.join(update.consumers)}")
        journal.document["input_pins"] = records
        journal.save()
        return revisions

    def _prepare_all(self, targets: tuple[Target, ...], options: SyncOptions, journal: Journal,
                     witnesses: dict[str, CleanCheckout]) -> dict[str, Prepared]:
        storage_locks = {target.repository.common_dir: Lock() for target in targets}

        def prepare(index: int, target: Target) -> Prepared:
            name = target.repository.name
            # Linked worktrees share Git metadata; never capture them concurrently.
            with error_context(name), storage_locks[target.repository.common_dir]:
                item = self.git.prepare(target.repository.path, journal.directory / f"trial-{index}", target.baseline, options.dirty_mode, options.message, options.commit_scope, remote=target.remote, witness=witnesses.get(name), remote_url=target.baseline_url)
                item.lock_state = physical_file(item.trial / "flake.lock")
                self._check_push_base(target, item)
                return item

        prepared: dict[str, Prepared] = {}
        journal.action("preparing")
        with ThreadPoolExecutor(max_workers=min(MAX_PREPARATIONS, len(targets))) as executor:
            futures = {}
            try:
                for index, target in enumerate(targets):
                    self.report(f"Rehearsing {target.repository.name}")
                    futures[executor.submit(prepare, index, target)] = target.repository.name
                for future in as_completed(futures):
                    name = futures[future]
                    item = future.result()
                    prepared[name] = item
                    journal.repository(name, {"state": "prepared", "head": item.head, "trial": os.fspath(item.trial)})
            except BaseException:
                for future in futures:
                    future.cancel()
                # Drain running rehearsals before releasing the workspace lock or failing the journal.
                raise
        return {target.repository.name: prepared[target.repository.name] for target in targets}

    def _check_push_base(self, target: Target, item: Prepared) -> None:
        """Refuse a push that would not fast-forward the tip its destination holds now."""
        remote = remote_head(self.runner, item.trial, target.push_url, target.push_ref)
        if remote is None or remote == item.head:
            return
        if remote != item.baseline:
            self.runner.git(item.trial, "fetch", "--no-tags", "--no-recurse-submodules", target.push_url, f"+{target.push_ref}:refs/flurry/push-base")
        if self.runner.git_status(item.trial, "merge-base", "--is-ancestor", remote, item.head, allowed=(0, 1)):
            raise FlurryError(f"{target.repository.name}: planned push is not fast-forward: {target.push_remote}/{target.push_ref} is at {remote}, "
                              f"which the prepared commit {item.head} does not contain; reconcile published history manually (no force pushes)")

    def resume(self, config: Config, run_id: str) -> Journal:
        with workspace_lock(config.root, self.runner):
            data = load_journal(config.root, run_id)
            with error_context(f"run {run_id}"):
                if data.get("status") == "complete":
                    raise FlurryError("this run is already complete; start a new sync")
                if data.get("config_digest") != config_digest(config.root):
                    raise FlurryError(f"configuration (flurry.toml, flurry.local.toml in {config.root}) changed since the run; inspect recovery data and start a new plan")
                action = data.get("action")
                if not isinstance(action, str) or action.startswith("promoting:"):
                    interrupted = action.partition(":")[2] if isinstance(action, str) else "an unknown repository"
                    raise FlurryError(f"promotion of {interrupted} was interrupted and requires manual recovery before resuming; "
                                      f"inspect the retained trial and the Git recovery refs under refs/flurry/{run_id}/ in that checkout")
                repositories = data.get("repositories")
                if not isinstance(repositories, dict):
                    raise FlurryError("malformed journal: 'repositories' is not a table")
                checkpoints: list[tuple[Path, str]] = []
                pending_changes: dict[str, tuple[InputChange, ...]] = {}
                for name, value in repositories.items():
                    if not isinstance(value, dict) or not isinstance(value.get("path"), str) or not isinstance(value.get("checkpoint"), str):
                        raise FlurryError(f"malformed journal: repository {name!r} has no path/checkpoint")
                    path = Path(value["path"])
                    if path.is_symlink() or not path.resolve().is_relative_to(config.root):
                        raise FlurryError(f"repository {name!r} was journalled at {path}, which is a symlink or outside the workspace {config.root}")
                    if not matches_checkpoint(path, self.runner, value["checkpoint"]):
                        raise FlurryError(f"{name}: checkout changed since the last checkpoint ({path}); refusing automatic resume, review a new plan")
                    checkpoints.append((path, value["checkpoint"]))
                    if value.get("state") != "published" and "pending_input_changes" in value:
                        pending = value["pending_input_changes"]
                        if not isinstance(pending, list):
                            raise FlurryError(f"malformed journal: pending input changes for {name!r} are not a list")
                        pending_changes[name] = tuple(InputChange.from_record(change) for change in pending)
                raw = data.get("options")
                if not isinstance(raw, dict) or not isinstance(raw.get("excludes"), list):
                    raise FlurryError("malformed journal: 'options' or its exclusions are missing")
                mode, scope, message, check = (raw.get(key) for key in ("dirty_mode", "commit_scope", "message", "check_mode"))
                if not isinstance(mode, str) or not isinstance(check, str) or (scope is not None and not isinstance(scope, str)) or (message is not None and not isinstance(message, str)):
                    raise FlurryError(f"malformed journal: invalid options {raw!r}")
                excludes = raw["excludes"]
                if not all(isinstance(item, str) for item in excludes):
                    raise FlurryError(f"malformed journal: invalid exclusions {excludes!r}")
                if config.excludes != tuple(excludes):
                    raise FlurryError(f"exclusions differ from the interrupted run (then: {', '.join(excludes) or 'none'}; "
                                      f"now: {', '.join(config.excludes) or 'none'}); repeat its original --exclude flags")
                raw_inventory = data.get("inventory")
                if not isinstance(raw_inventory, list):
                    raise FlurryError("the journal has no valid inventory; inspect recovery data and create a new plan")
                previous_inventory = tuple(InventoryEntry.from_dict(entry) for entry in raw_inventory)
                raw_updates = raw.get("update_inputs", [])
                if not isinstance(raw_updates, list) or not all(isinstance(item, str) for item in raw_updates):
                    raise FlurryError(f"malformed journal: invalid input update options {raw_updates!r}")
                pins = data.get("input_pins")
                if "input_pins" in data and (not isinstance(pins, dict) or not raw_updates):
                    raise FlurryError("malformed journal: resolved input pins without matching --update-input options")
                options = SyncOptions(mode, scope, message, check, tuple(excludes), tuple(raw_updates))
        self.report(f"Resuming {run_id} with a fresh validated plan; uncertain pushes are rechecked, never force-replayed")
        return self.run(config, options, ResumeGuard(str(data["config_digest"]), tuple(checkpoints), previous_inventory,
                                                     pins, pending_changes))
