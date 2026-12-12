from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .nix import Input
from .process import FlurryError
from .source import Source
from .workspace import WorkspaceGraph


GitTrack = tuple[str, str | None, str]


def _track(source: Source) -> GitTrack:
    return source.repository_id, source.ref, source.directory


@dataclass(frozen=True)
class InputTarget:
    repository: str
    name: str

    def to_dict(self) -> dict[str, str]:
        return {"repository": self.repository, "input": self.name}

    def __str__(self) -> str:
        return f"{self.repository}.{self.name}"


@dataclass(frozen=True)
class InputUpdate:
    name: str | None
    inputs: Mapping[InputTarget, Source]
    provider: str | None

    @property
    def source(self) -> Source:
        return next(iter(self.inputs.values()))

    @property
    def consumers(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(target.repository for target in self.inputs))

    @property
    def journal_key(self) -> str:
        return self.name if self.name is not None else json.dumps(_track(self.source), separators=(",", ":"))

    @property
    def label(self) -> str:
        return self.name if self.name is not None else self.source.url

    def pin_record(self, revision: str) -> dict[str, object]:
        identity, ref, directory = _track(self.source)
        return {"repository_id": identity, "ref": ref, "directory": directory, "revision": revision}

    def to_dict(self) -> dict[str, object]:
        group = {"input": self.name} if self.name is not None else {"inputs": [target.to_dict() for target in self.inputs]}
        return group | {"source": self.source.url, "repositories": list(self.consumers), "provider": self.provider}


@dataclass(frozen=True)
class SkippedInput:
    target: InputTarget
    reason: str

    def to_dict(self) -> dict[str, str]:
        return self.target.to_dict() | {"reason": self.reason}

    def __str__(self) -> str:
        return f"Skipping {self.target}: {self.reason}"


@dataclass(frozen=True)
class InputSelection:
    updates: tuple[InputUpdate, ...]
    skipped: tuple[SkippedInput, ...]


def _require_top_level(name: str) -> None:
    if (not name or name.startswith("-") or "/" in name or name in (".", "..")
            or any(ord(c) < 32 or ord(c) == 127 for c in name)):
        raise FlurryError(f"--update-input requires a top-level input name, got {name!r}")


def select_input_updates(names: tuple[str, ...], graph: WorkspaceGraph,
                         declarations: Mapping[Path, tuple[Input, ...]]) -> InputSelection:
    if not names:
        return InputSelection((), ())
    names = tuple(dict.fromkeys(names))
    wildcard = "*" in names
    if wildcard and len(names) != 1:
        raise FlurryError("--update-input '*' cannot be combined with named input updates")
    providers = {InputTarget(edge.consumer.name, edge.input.name): edge.provider for edge in graph.edges}
    declared = {InputTarget(repo.name, item.name): item
                for repo in graph.order for item in declarations.get(repo.path, ())}
    if wildcard:
        groups: dict[tuple[GitTrack, str | None], dict[InputTarget, Source]] = {}
        skipped: list[SkippedInput] = []
        for target, item in declared.items():
            provider = providers.get(target)
            if item.follows is not None:
                skipped.append(SkippedInput(target, "follows another input"))
            elif item.fixed:
                skipped.append(SkippedInput(target, "fixed rev or narHash"))
            elif item.source is None or not item.can_refresh:
                skipped.append(SkippedInput(target, "not an explicit Git source"))
            elif provider is not None and provider.excluded:
                skipped.append(SkippedInput(target, f"excluded provider {provider.name}"))
            else:
                _require_top_level(target.name)
                key = (_track(item.source), provider.name if provider is not None else None)
                groups.setdefault(key, {})[target] = item.source
        return InputSelection(tuple(InputUpdate(None, inputs, provider) for (_, provider), inputs in groups.items()),
                              tuple(skipped))

    updates: list[InputUpdate] = []
    for name in names:
        _require_top_level(name)
        inputs: dict[InputTarget, Source] = {}
        matched_providers: set[str | None] = set()
        for target, item in declared.items():
            if target.name != name or item.follows is not None:
                continue
            if item.source is None or not item.can_refresh:
                source = "a source that is not Git" if item.source is None else item.source.url
                raise FlurryError(f"{target}: --update-input requires a mutable Git input (not a fixed rev or narHash); it is declared as {source}")
            provider = providers.get(target)
            if provider is not None and provider.excluded:
                raise FlurryError(f"{target}: --update-input would advance excluded provider {provider.name}")
            inputs[target] = item.source
            matched_providers.add(provider.name if provider is not None else None)
        if not inputs:
            selected = ", ".join(repo.name for repo in graph.order) or "none"
            raise FlurryError(f"--update-input {name}: no selected flake declares this direct input (follows aliases have no pin of their own); selected: {selected}")
        if len({_track(source) for source in inputs.values()}) != 1 or len(matched_providers) != 1:
            details = ", ".join(f"{target.repository}: {source.url}" for target, source in inputs.items())
            raise FlurryError(f"--update-input {name}: conflicting sources, refs or providers: {details}")
        updates.append(InputUpdate(name, inputs, matched_providers.pop()))
    return InputSelection(tuple(updates), ())
