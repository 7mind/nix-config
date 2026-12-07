from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .nix import Input
from .process import FlurryError
from .source import Source
from .workspace import WorkspaceGraph


def _track(source: Source) -> tuple[str, str | None, str]:
    return source.repository_id, source.ref, source.directory


@dataclass(frozen=True)
class InputUpdate:
    name: str
    consumers: Mapping[str, Source]
    provider: str | None

    @property
    def source(self) -> Source:
        return next(iter(self.consumers.values()))

    def pin_record(self, revision: str) -> dict[str, object]:
        identity, ref, directory = _track(self.source)
        return {"repository_id": identity, "ref": ref, "directory": directory, "revision": revision}

    def to_dict(self) -> dict[str, object]:
        return {"input": self.name, "source": self.source.url,
                "repositories": list(self.consumers), "provider": self.provider}


def select_input_updates(names: tuple[str, ...], graph: WorkspaceGraph,
                         declarations: Mapping[Path, tuple[Input, ...]]) -> tuple[InputUpdate, ...]:
    if not names:
        return ()
    providers = {(edge.consumer.name, edge.input.name): edge.provider for edge in graph.edges}
    updates: list[InputUpdate] = []
    for name in dict.fromkeys(names):
        if (not name or name.startswith("-") or "/" in name or name in (".", "..")
                or any(ord(c) < 32 or ord(c) == 127 for c in name)):
            raise FlurryError(f"--update-input requires a top-level input name, got {name!r}")
        consumers: dict[str, Source] = {}
        matched_providers: set[str | None] = set()
        for repo in graph.order:
            for item in declarations.get(repo.path, ()):
                if item.name != name or item.follows is not None:
                    continue
                if item.source is None or not item.can_refresh:
                    declared = "a source that is not Git" if item.source is None else item.source.url
                    raise FlurryError(f"{repo.name}.{name}: --update-input requires a mutable Git input (not a fixed rev or narHash); it is declared as {declared}")
                provider = providers.get((repo.name, name))
                if provider is not None and provider.excluded:
                    raise FlurryError(f"{repo.name}.{name}: --update-input would advance excluded provider {provider.name}")
                consumers[repo.name] = item.source
                matched_providers.add(provider.name if provider is not None else None)
        if not consumers:
            selected = ", ".join(repo.name for repo in graph.order) or "none"
            raise FlurryError(f"--update-input {name}: no selected flake declares this direct input (follows aliases have no pin of their own); selected: {selected}")
        if len({_track(source) for source in consumers.values()}) != 1 or len(matched_providers) != 1:
            details = ", ".join(f"{repo}: {source.url}" for repo, source in consumers.items())
            raise FlurryError(f"--update-input {name}: conflicting sources, refs or providers: {details}")
        updates.append(InputUpdate(name, consumers, matched_providers.pop()))
    return tuple(updates)
