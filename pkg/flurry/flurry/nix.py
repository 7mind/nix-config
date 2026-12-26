from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .process import FlurryError, Runner, command_line, error_context, redact
from .source import Source, is_full_revision, parse_source


@dataclass(frozen=True)
class Input:
    name: str
    source: Source | None
    follows: str | None
    explicit_git: bool = False
    hash_pinned: bool = False

    @property
    def fixed(self) -> bool:
        return self.hash_pinned or (self.source is not None and self.source.rev is not None)

    @property
    def can_refresh(self) -> bool:
        return self.explicit_git and self.source is not None and not self.fixed


@dataclass(frozen=True)
class LockedRevision:
    revision: str
    last_modified: str | None

    @classmethod
    def from_lock(cls, value: object) -> LockedRevision | None:
        if not isinstance(value, dict) or value.get("type") not in ("git", "github", "gitlab"):
            return None
        revision = value.get("rev")
        if not is_full_revision(revision):
            return None
        seconds = value.get("lastModified")
        timestamp = None
        if type(seconds) is int:
            try:
                timestamp = datetime.fromtimestamp(seconds, timezone.utc).isoformat()
            except (OverflowError, OSError, ValueError):
                pass  # The date is informational; an unusable date is not a failed pin.
        return cls(revision, timestamp)

    @classmethod
    def from_record(cls, value: object) -> LockedRevision:
        if isinstance(value, dict):
            revision, timestamp = value.get("revision"), value.get("last_modified")
            if is_full_revision(revision):
                if timestamp is None:
                    return cls(revision, None)
                if isinstance(timestamp, str):
                    try:
                        parsed = datetime.fromisoformat(timestamp)
                        if parsed.utcoffset() == timezone.utc.utcoffset(None) and parsed.isoformat() == timestamp:
                            return cls(revision, timestamp)
                    except ValueError:
                        pass
        raise FlurryError("Malformed locked revision in run journal")

    def to_dict(self) -> dict[str, str | None]:
        return {"revision": self.revision, "last_modified": self.last_modified}

    def __str__(self) -> str:
        return f"{self.revision[:12]} ({self.last_modified or 'source date unavailable'})"


@dataclass(frozen=True)
class LockGraph:
    nodes: Mapping[str, object]
    root: str
    path: Path

    @classmethod
    def read(cls, path: Path) -> LockGraph:
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            raise FlurryError(f"Cannot read lock graph: {path}: {error}") from error
        if not isinstance(data, dict) or not isinstance(data.get("nodes"), dict) or not isinstance(data.get("root"), str):
            raise FlurryError(f"Malformed lock graph (no 'nodes' table or 'root' name): {path}")
        graph = cls(data["nodes"], data["root"], path)
        graph.node(graph.root)
        return graph

    def node(self, key: str) -> dict[str, object]:
        value = self.nodes.get(key)
        if not isinstance(value, dict):
            raise FlurryError(f"Missing lock node {key!r} in {self.path}")
        return value

    def _inputs(self, key: str) -> dict[str, object]:
        value = self.node(key).get("inputs", {})
        if not isinstance(value, dict):
            raise FlurryError(f"Malformed inputs of lock node {key!r} in {self.path}")
        return value

    def _resolve(self, reference: object, visiting: frozenset[tuple[str, ...]]) -> str:
        if isinstance(reference, str):
            self.node(reference)
            return reference
        if not isinstance(reference, list) or not all(isinstance(part, str) and part for part in reference):
            raise FlurryError(f"Malformed lock follows reference {reference!r} in {self.path}")
        key = tuple(reference)
        if key in visiting:
            raise FlurryError(f"Cycle in lock follows {'/'.join(key)} in {self.path}")
        current = self.root
        for part in reference:
            children = self._inputs(current)
            if part not in children:
                raise FlurryError(f"Unresolved lock follows {'/'.join(key)} in {self.path}: lock node {current!r} has no input {part!r}")
            with error_context(f"input {part!r} of lock node {current!r}"):
                current = self._resolve(children[part], visiting | {key})
        return current

    def children(self, key: str) -> dict[str, str]:
        resolved = {}
        for name, reference in self._inputs(key).items():
            with error_context(f"input {name!r} of lock node {key!r}"):
                resolved[name] = self._resolve(reference, frozenset())
        return resolved

    def git_revisions(self) -> dict[str, LockedRevision]:
        revisions = {}
        for name, reference in self._inputs(self.root).items():
            # A follows alias has no lock of its own.
            if isinstance(reference, str) and (pin := LockedRevision.from_lock(self.node(reference).get("locked"))) is not None:
                revisions[name] = pin
        return revisions


class Nix:
    def __init__(self, runner: Runner):
        self.runner = runner

    def _preflight(self, path: Path) -> Path:
        root = path.resolve()
        if not root.is_dir():
            raise FlurryError(f"Flake root is not a directory: {path}")
        for name in ("flake.nix", "flake.lock"):
            candidate = root / name
            if candidate.is_symlink():
                raise FlurryError(f"Refusing symlink flake boundary: {candidate} -> {candidate.readlink()}")
        return root

    def _argv(self, arguments: Sequence[str]) -> list[str]:
        return [
            "nix", "--extra-experimental-features", "nix-command flakes",
            "--option", "accept-flake-config", "false",
            "--option", "allow-import-from-derivation", "false", *arguments,
        ]

    def _command(self, arguments: Sequence[str], path: Path) -> bytes:
        return self.runner.run(self._argv(arguments), path)

    def inputs(self, path: Path, *, base: Path | None = None) -> tuple[Input, ...]:
        path = self._preflight(path)
        declaration = path / "flake.nix"
        if not declaration.is_file():
            raise FlurryError(f"No flake declaration: {declaration}")
        expression = 'flake: builtins.mapAttrs (_: input: if builtins.isAttrs input then builtins.removeAttrs input [ "inputs" ] else input) (flake.inputs or {})'
        with error_context(f"cannot evaluate the inputs of {declaration}"):
            data = self._command([
                "eval", "--offline", "--json", "--file", str(declaration),
                "--apply", expression,
            ], path)
        try:
            values = json.loads(data)
        except (ValueError, UnicodeError) as error:
            raise FlurryError(f"Nix printed invalid JSON for the inputs of {declaration}: {error}") from error
        if not isinstance(values, dict):
            raise FlurryError(f"Flake inputs must be an attribute set: {declaration}")
        inputs: list[Input] = []
        for name, value in sorted(values.items()):
            if not isinstance(name, str) or not name or name.startswith("-") or any(ord(c) < 32 for c in name):
                raise FlurryError(f"Invalid flake input name {name!r} in {declaration}")
            with error_context(f"{declaration}: input {name}"):
                if isinstance(value, dict) and "follows" in value:
                    follows = value["follows"]
                    if not isinstance(follows, str) or any(not part or part in (".", "..") for part in follows.split("/")) and follows != "":
                        raise FlurryError(f"invalid follows path {follows!r}")
                    inputs.append(Input(name, None, follows))
                elif isinstance(value, (dict, str)):
                    source = parse_source(value, path if base is None else base)
                    attrs = {"url": value} if isinstance(value, str) else value
                    url = attrs.get("url")
                    explicit_git = (attrs["type"] in ("git", "github", "gitlab") if "type" in attrs else
                                    isinstance(url, str) and url.startswith(("git+", "github:", "gitlab:")))
                    inputs.append(Input(name, source, None, explicit_git=explicit_git, hash_pinned="narHash" in attrs))
                else:
                    raise FlurryError(f"a source declaration must be a URL or an attribute set, got {value!r}")
        return tuple(inputs)

    def resolve_revision(self, path: Path, source: Source) -> str:
        path = self._preflight(path)
        # `flake prefetch` applies CLI registry redirects even to explicit Git references.
        expression = '''{ source }:
          let attrs = builtins.parseFlakeRef source;
          in { revision =
            if builtins.elem attrs.type [ "git" "github" "gitlab" ]
            then (builtins.fetchTree (builtins.removeAttrs attrs [ "dir" ])).rev or null
            else throw "Expected an explicit Git flake reference";
          }'''
        with error_context(f"cannot resolve the current revision of {source.url}"):
            data = self._command([
                "--extra-experimental-features", "fetch-tree", "eval", "--json", "--impure", "--refresh",
                "--expr", expression, "--argstr", "source", source.url, "revision",
            ], path)
        try:
            revision = json.loads(data)
        except (ValueError, UnicodeError) as error:
            raise FlurryError(f"Nix printed invalid JSON for the revision of {source.url}: {error}") from error
        if not is_full_revision(revision):
            raise FlurryError(f"Nix did not return a full Git revision for {source.url}, but {revision!r}")
        return revision

    def update(self, path: Path, names: Sequence[str], *, overrides: Mapping[str, str] | None = None) -> None:
        path = self._preflight(path)
        if overrides and not set(overrides).issubset(names):
            raise FlurryError(f"Pinned overrides ({', '.join(sorted(set(overrides) - set(names)))}) are not among the inputs to update in {path}")
        if not names:
            return
        invalid = [name for name in names if not name or name.startswith("-") or any(ord(c) < 32 for c in name)]
        if invalid:
            raise FlurryError(f"Invalid input names to update in {path}: {invalid!r}")
        args = ["flake", "update", "--refresh"]
        if overrides:
            # Overrides normally imply no writes. An explicit output path retains the generated lock.
            args += ["--output-lock-file", str(path / "flake.lock")]
            for name, reference in overrides.items():
                args += ["--override-input", name, reference]
        self._command([*args, *names], path)

    def check(self, path: Path, full: bool, *, report: Callable[[str], None], require_lock: bool = False) -> None:
        path = self._preflight(path)
        arguments = ["flake", "check", "--no-write-lock-file"]
        if require_lock:
            arguments.append("--no-update-lock-file")
        if not full:
            arguments.append("--no-build")
        argv = self._argv(arguments)
        command = command_line(argv, path)
        report(f"Checking: {command}")
        try:
            self.runner.run(argv, path)
        except FlurryError as error:
            # Runner failures already end with the command; test doubles and other errors may not.
            reproduction = "" if command in str(error) else f"\n  command: {command}"
            raise FlurryError(redact(f"Nix check failed in {path}: {error}{reproduction}")) from error

    def locked_revisions(self, path: Path) -> dict[str, LockedRevision]:
        lock = self._preflight(path) / "flake.lock"
        return LockGraph.read(lock).git_revisions() if lock.exists() else {}

    def locked_inputs(self, path: Path) -> Mapping[str, Source]:
        path = self._preflight(path)
        graph = LockGraph.read(path / "flake.lock")
        result: dict[str, Source] = {}
        for name, reference in sorted(graph.children(graph.root).items()):
            target = graph.node(reference)
            locked = target.get("locked")
            if locked is None and reference == graph.root:
                continue
            if not isinstance(locked, dict):
                raise FlurryError(f"Lock node {reference!r} for input {name} has no locked source in {graph.path}")
            with error_context(f"{graph.path}: locked input {name}"):
                source = parse_source(locked | {"flake": target.get("flake", True)}, path)
            if source is not None:
                result[name] = source
        return result
