from __future__ import annotations

import json
import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .process import FlurryError, Runner, redact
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
class LockGraph:
    nodes: Mapping[str, object]
    root: str

    @classmethod
    def read(cls, path: Path) -> LockGraph:
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            raise FlurryError(f"Cannot read lock graph: {path}: {error}") from error
        if not isinstance(data, dict) or not isinstance(data.get("nodes"), dict) or not isinstance(data.get("root"), str):
            raise FlurryError(f"Malformed lock graph: {path}")
        graph = cls(data["nodes"], data["root"])
        graph.node(graph.root)
        return graph

    def node(self, key: str) -> dict[str, object]:
        value = self.nodes.get(key)
        if not isinstance(value, dict):
            raise FlurryError(f"Missing lock node: {key}")
        return value

    def _inputs(self, key: str) -> dict[str, object]:
        value = self.node(key).get("inputs", {})
        if not isinstance(value, dict):
            raise FlurryError(f"Malformed lock node inputs: {key}")
        return value

    def _resolve(self, reference: object, visiting: frozenset[tuple[str, ...]]) -> str:
        if isinstance(reference, str):
            self.node(reference)
            return reference
        if not isinstance(reference, list) or not all(isinstance(part, str) and part for part in reference):
            raise FlurryError("Malformed lock follows reference")
        key = tuple(reference)
        if key in visiting:
            raise FlurryError("Cycle in lock follows: " + "/".join(key))
        current = self.root
        for part in reference:
            children = self._inputs(current)
            if part not in children:
                raise FlurryError("Unresolved lock follows: " + "/".join(key))
            current = self._resolve(children[part], visiting | {key})
        return current

    def children(self, key: str) -> dict[str, str]:
        return {name: self._resolve(reference, frozenset()) for name, reference in self._inputs(key).items()}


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
                raise FlurryError(f"Refusing symlink flake boundary: {candidate}")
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
        data = self._command([
            "eval", "--offline", "--json", "--file", str(declaration),
            "--apply", expression,
        ], path)
        try:
            values = json.loads(data)
        except (ValueError, UnicodeError) as error:
            raise FlurryError(f"Invalid Nix declaration JSON in {path}") from error
        if not isinstance(values, dict):
            raise FlurryError(f"Flake inputs must be an attribute set: {path}")
        inputs: list[Input] = []
        for name, value in sorted(values.items()):
            if not isinstance(name, str) or not name or name.startswith("-") or any(ord(c) < 32 for c in name):
                raise FlurryError("Invalid flake input name")
            if isinstance(value, dict) and "follows" in value:
                follows = value["follows"]
                if not isinstance(follows, str) or any(not part or part in (".", "..") for part in follows.split("/")) and follows != "":
                    raise FlurryError(f"Invalid follows path for {name}")
                inputs.append(Input(name, None, follows))
            elif isinstance(value, (dict, str)):
                source = parse_source(value, path if base is None else base)
                attrs = {"url": value} if isinstance(value, str) else value
                url = attrs.get("url")
                explicit_git = (attrs["type"] in ("git", "github", "gitlab") if "type" in attrs else
                                isinstance(url, str) and url.startswith(("git+", "github:", "gitlab:")))
                inputs.append(Input(name, source, None, explicit_git=explicit_git, hash_pinned="narHash" in attrs))
            else:
                raise FlurryError(f"Invalid source declaration for {name}")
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
        data = self._command([
            "--extra-experimental-features", "fetch-tree", "eval", "--json", "--impure", "--refresh",
            "--expr", expression, "--argstr", "source", source.url, "revision",
        ], path)
        try:
            revision = json.loads(data)
        except (ValueError, UnicodeError) as error:
            raise FlurryError(f"Invalid Nix revision JSON for {source.url}") from error
        if not is_full_revision(revision):
            raise FlurryError(f"Nix did not return a full Git revision for {source.url}")
        return revision

    def update(self, path: Path, names: Sequence[str], *, overrides: Mapping[str, str] | None = None) -> None:
        path = self._preflight(path)
        if overrides and not set(overrides).issubset(names):
            raise FlurryError("Pinned overrides must correspond to targeted input names")
        if not names:
            return
        if any(not name or name.startswith("-") or any(ord(c) < 32 for c in name) for name in names):
            raise FlurryError("Invalid targeted input name")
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
        command = redact(f"cd {shlex.quote(str(path))} && {shlex.join(argv)}")
        report(f"Checking: {command}")
        try:
            self.runner.run(argv, path)
        except FlurryError as error:
            raise FlurryError(redact(f"Nix check failed: {command}\n{error}")) from error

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
                raise FlurryError(f"Lock node for {name} has no locked source")
            source = parse_source(locked | {"flake": target.get("flake", True)}, path)
            if source is not None:
                result[name] = source
        return result
