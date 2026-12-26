from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Sequence

from .git import Git
from .nix import Nix
from .output import ColourMode, Console, Tone
from .permissions import Permissions
from .process import FlurryError, Runner, command_line, printable, redact, shown_url
from .pull import Pull
from .state import Journal, workspace_lock
from .sync import Sync, SyncOptions, plan_sync
from .workspace import Config, build_graph, discover, init_config, load_config


COMMAND_TIMEOUT = 900.0
STATUS = ("status", "--porcelain=v1", "--untracked-files=all")
# A synchronization ends by naming the commands that took this long, at most this many.
SLOW_COMMAND_SECONDS = 1.0
SLOW_COMMANDS_LISTED = 5


def _common(parser: argparse.ArgumentParser, suppress: bool) -> None:
    default = argparse.SUPPRESS
    parser.add_argument("--root", type=Path, default=default if suppress else Path.cwd(), help="Workspace directory (default: current directory)")
    parser.add_argument("--exclude", dest="exclude" if suppress else "global_excludes", action="append", default=default if suppress else [], metavar="PATTERN", help="Add a workspace-relative exclusion; repeatable")
    parser.add_argument("--json", action="store_true", default=default if suppress else False, help="Machine-readable output (never coloured)")
    parser.add_argument("--verbose", action="store_true", default=default if suppress else False, help="Log subprocess commands and elapsed times to stderr")
    parser.add_argument("--color", choices=tuple(mode.value for mode in ColourMode), default=default if suppress else ColourMode.AUTO.value, help="Colour output: auto on terminals, always, or never (default: auto; respects NO_COLOR)")
    parser.add_argument("--timeout", type=float, default=default if suppress else COMMAND_TIMEOUT, help="Timeout per Git/Nix/API command, in seconds")


def _sync_options(parser: argparse.ArgumentParser) -> None:
    policy = parser.add_mutually_exclusive_group()
    policy.add_argument("--preserve", "--without-committing", action="store_true", help="Keep existing edits local; generated lock commits are still published")
    policy.add_argument("--commit", choices=("staged", "all"), metavar="{staged,all}", help="Commit this explicit scope of existing edits before synchronization")
    parser.add_argument("--message", metavar="MESSAGE", help="Required message for --commit")
    parser.add_argument("--check", choices=("eval", "full", "none"), default="eval", help="Validation before publication (default: eval)")
    parser.add_argument("--update-input", action="append", default=[], metavar="NAME",
                        help="Pin a named top-level Git input across selected flakes (repeatable), or use '*' for all mutable Git inputs")


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="flurry", description="A little swarm of flakes: dependency-ordered Nix workspace maintenance.")
    _common(result, False)
    result.set_defaults(exclude=[])
    commands = result.add_subparsers(dest="command", required=True)
    for name, description in (
        ("init", "Create a default local workspace configuration without overwriting"),
        ("status", "Inspect sibling checkouts without fetching"),
        ("graph", "Show provider-to-consumer dependencies"),
        ("plan", "Preview synchronization; no fetch, commit or push"),
        ("sync", "Rebase and publish work and generated locks in dependency order"),
        ("pull", "Clone writable transitive dependencies at branch tips"),
        ("resume", "Revalidate and retry an interrupted synchronization"),
    ):
        command = commands.add_parser(name, help=description, description=description)
        _common(command, True)
        if name in ("sync", "plan"):
            _sync_options(command)
        if name == "sync":
            command.add_argument("--dry-run", action="store_true", help="Offline plan only, same as plan")
        if name == "pull":
            command.add_argument("flake", help="Local checkout, configured name or explicit flake reference")
            command.add_argument("--dry-run", action="store_true", help="Discover and check access, without cloning")
        if name == "resume":
            command.add_argument("run_id", help="Run ID from .flurry/runs/")
    return result


@dataclass(frozen=True)
class Invocation:
    """What every command that reads the workspace works with."""
    args: argparse.Namespace
    console: Console
    config: Config
    runner: Runner
    nix: Nix
    report: Callable[[str], None]


def _options(args: argparse.Namespace, excludes: tuple[str, ...]) -> SyncOptions:
    mode = "commit" if args.commit is not None else "preserve" if args.preserve else "reject"
    if args.message is not None and args.commit is None:
        raise FlurryError("--message requires --commit {staged,all}")
    return SyncOptions(mode, args.commit, args.message, args.check, excludes, tuple(args.update_input))


def _status(run: Invocation) -> int:
    console = run.console
    rows = [{
        "name": repo.name, "path": str(repo.path), "branch": repo.branch,
        "head": repo.head, "upstream": repo.upstream,
        "origin": shown_url(repo.origin) if repo.origin is not None else None,
        "excluded": repo.excluded,
        "changes": run.runner.git_text(repo.path, *STATUS),
        "common_dir": str(repo.common_dir),
    } for repo in discover(run.config, run.runner)]
    if run.args.json:
        console.document({"repositories": rows, "remote_freshness": "not fetched"})
        return 0
    console.line("Local state only; remotes not fetched.", Tone.MUTED)
    for row in rows:
        state = "excluded" if row["excluded"] else "dirty" if row["changes"] else "clean"
        tone = Tone.MUTED if row["excluded"] else Tone.WARNING if row["changes"] else Tone.SUCCESS
        name = console.style(row['name'], Tone.NAME)
        branch = console.style(row['branch'], Tone.PLAIN) if row['branch'] else console.style('DETACHED', Tone.ERROR)
        console.line(f"{name}: {branch} [{console.style(state, tone)}]", Tone.PLAIN)
        if row["changes"]:
            console.line(row["changes"], Tone.WARNING)
    return 0


def _graph(run: Invocation) -> int:
    console = run.console
    graph = build_graph(discover(run.config, run.runner), run.nix)
    rows = [{"provider": edge.provider.name, "consumer": edge.consumer.name,
             "input": edge.input.name, "excluded": edge.provider.excluded,
             "fixed": edge.input.fixed} for edge in graph.edges]
    order = [repo.name for repo in graph.order]
    if run.args.json:
        console.document({"order": order, "edges": rows})
        return 0
    for row in rows:
        boundary = " [excluded]" if row["excluded"] else " [fixed pin]" if row["fixed"] else ""
        provider = console.style(row['provider'], Tone.NAME)
        consumer = console.style(row['consumer'], Tone.NAME)
        console.line(f"{provider} -> {consumer} ({row['input']}){console.style(boundary, Tone.WARNING)}", Tone.PLAIN)
    console.line("Publication order: " + " -> ".join(console.style(name, Tone.NAME) for name in order), Tone.INFO)
    return 0


def _plan(run: Invocation) -> int:
    console = run.console
    options = _options(run.args, run.config.excludes)
    plan = plan_sync(run.config, run.runner, run.nix, options)
    current_pins = plan.current_pins(run.nix)
    if run.args.json:
        console.document(plan.to_dict() | {"current_pins": [
            target.to_dict() | {"current": pin.to_dict() if pin is not None else None}
            for target, pin in current_pins.items()
        ]})
        return 0
    console.line(plan.to_dict()["notice"], Tone.WARNING)
    for target in plan.targets:
        name = console.style(target.repository.name, Tone.NAME)
        baseline = console.style(f"{target.remote}/{target.baseline.removeprefix('refs/heads/')}", Tone.INFO)
        destination = console.style(f"{target.push_remote}/{target.push_ref}", Tone.INFO)
        console.line(f"{name}: rebase on {baseline}; push {destination}", Tone.PLAIN)
        changes = run.runner.git_text(target.repository.path, *STATUS)
        if changes:
            console.line(changes, Tone.WARNING)
    for update in plan.input_updates:
        resolution = f"published {update.provider}" if update.provider is not None else f"resolve {update.source.url} once"
        if update.name is None:
            console.line(f"Pin {', '.join(map(str, update.inputs))}: {resolution}", Tone.INFO)
        else:
            console.line(f"Pin {update.name}: {resolution}; flakes: {', '.join(update.consumers)}", Tone.INFO)
    for target, pin in current_pins.items():
        console.line(f"Current pin {target}: {pin or 'not locked'} → unresolved", Tone.MUTED)
    for skip in plan.input_update_skips:
        console.line(str(skip), Tone.MUTED)
    if "*" in options.update_inputs and not plan.input_updates:
        console.line("No eligible mutable Git inputs to pin.", Tone.MUTED)
    console.line(f"Existing edits: {options.dirty_mode}; generated locks: commit and publish; checks: {options.check_mode}", Tone.INFO)
    return 0


def time_report(runner: Runner, seconds: float) -> str:
    """Where a synchronization spent its time: Git includes the checkout's own push hooks, Nix its downloads."""
    slowest = runner.slowest(SLOW_COMMANDS_LISTED, SLOW_COMMAND_SECONDS)
    lines = [f"Time: {seconds:.1f} s." + (" Slowest commands:" if slowest else "")]
    lines += [f"  {timing.seconds:6.1f} s  {command_line(timing.args, timing.cwd)}" for timing in slowest]
    return "\n".join(lines)


def _timed(run: Invocation, synchronize: Callable[[], Journal]) -> Journal:
    started = monotonic()
    try:
        return synchronize()
    finally:
        run.console.diagnostic(time_report(run.runner, monotonic() - started), Tone.MUTED)


def _sync(run: Invocation) -> int:
    if run.args.dry_run:
        return _plan(run)
    options = _options(run.args, run.config.excludes)
    if run.args.check == "none":
        run.console.diagnostic("Validation disabled explicitly (--check none).", Tone.WARNING)
    journal = _timed(run, lambda: Sync(run.runner, run.nix, Git(run.runner), run.report).run(run.config, options, None))
    if run.args.json:
        run.console.document(journal.document)
    else:
        run.console.line(f"Published selected flakes and lock updates. Run: {journal.path}", Tone.SUCCESS)
    return 0


def _resume(run: Invocation) -> int:
    journal = _timed(run, lambda: Sync(run.runner, run.nix, Git(run.runner), run.report).resume(run.config, run.args.run_id))
    if run.args.json:
        run.console.document(journal.document)
    else:
        run.console.line(f"Completed. Run: {journal.path}", Tone.SUCCESS)
    return 0


def _pull(run: Invocation) -> int:
    config = run.config
    reference = run.args.flake
    mappings: dict[str, str] = {}
    for settings in config.repositories:
        if settings.name == reference:
            if settings.path.exists():
                reference = str(settings.path)
            elif settings.source is not None:
                reference = settings.source.url
            else:
                raise FlurryError(f"{settings.name}: no checkout at {settings.path} and no source configured for it in flurry.toml")
        if settings.source is not None:
            mappings[settings.source.repository_id] = str(settings.path.relative_to(config.root))
    service = Pull(run.runner, run.nix, Permissions(run.runner, config.gitlab_hosts))
    if run.args.dry_run:
        plan = service.plan(reference, config.root, config.excludes, mappings)
        run.console.document(plan.to_dict())
        return 0 if plan.complete else 1
    with workspace_lock(config.root, run.runner):
        plan = service.plan(reference, config.root, config.excludes, mappings)
        results = service.apply(plan)
    run.console.document({"plan": plan.to_dict(), "results": [item.to_dict() for item in results]})
    return 0


COMMANDS: dict[str, Callable[[Invocation], int]] = {
    "status": _status, "graph": _graph, "plan": _plan, "sync": _sync, "resume": _resume, "pull": _pull,
}


def execute(args: argparse.Namespace, console: Console) -> int:
    if args.timeout <= 0:
        raise FlurryError(f"--timeout must be positive, got {args.timeout:g}")
    excludes = tuple(args.global_excludes + args.exclude)
    if args.command == "init":
        path = init_config(args.root, excludes)
        if args.json:
            console.document({"path": str(path)})
        else:
            console.line(f"Created {path}", Tone.SUCCESS)
        return 0
    config = load_config(args.root, excludes)
    report = lambda message: console.diagnostic(message, Tone.INFO)
    runner = Runner(os.environ, args.timeout, trace=report if args.verbose else None)
    return COMMANDS[args.command](Invocation(args, console, config, runner, Nix(runner), report))


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    console = Console(sys.stdout, sys.stderr, dict(os.environ), ColourMode(args.color), args.json)
    try:
        return execute(args, console)
    except (FlurryError, OSError, ValueError) as error:
        # Messages quote file names, refs and the output of other programs: nothing of that may steer the terminal.
        message = "\n".join("\t".join(map(printable, line.split("\t"))) for line in redact(str(error)).split("\n"))
        console.diagnostic(f"flurry: {message}", Tone.ERROR)
        return 1
    except KeyboardInterrupt:
        console.diagnostic("flurry: interrupted; inspect retained run/recovery data before retrying", Tone.ERROR)
        return 130
