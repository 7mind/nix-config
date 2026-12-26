from __future__ import annotations

import fnmatch
import json
import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .clean import REFS, CheckoutRefs, Context
from .nix import Input, Nix
from .process import FlurryError, Runner, error_context, shown_url
from .source import Source, describe, parse_source, shown

CONFIG_FILES = ("flurry.toml", "flurry.local.toml")


@dataclass(frozen=True)
class RepoSettings:
    name: str
    path: Path
    rebase_onto: str | None = None
    push_remote: str | None = None
    push_ref: str | None = None
    source: Source | None = None


@dataclass(frozen=True)
class Config:
    root: Path
    excludes: tuple[str, ...]
    repositories: tuple[RepoSettings, ...]
    gitlab_hosts: tuple[str, ...]


@dataclass(frozen=True)
class Repository:
    name: str
    path: Path
    common_dir: Path
    branch: str | None
    head: str | None
    origin: str | None
    upstream: str | None
    excluded: bool
    settings: RepoSettings
    checkout_refs: CheckoutRefs | None = None


@dataclass(frozen=True)
class Edge:
    consumer: Repository
    provider: Repository
    input: Input


@dataclass(frozen=True)
class WorkspaceGraph:
    order: tuple[Repository, ...]
    edges: tuple[Edge, ...]


def _value(value: object, label: str) -> str:
    if not isinstance(value, str) or not value or value.startswith("-") or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise FlurryError(f"Invalid {label} {shown(value)}: expected a non-empty string without control characters or a leading '-'")
    return value


def _exclude(value: object) -> str:
    pattern = _value(value, "exclusion pattern")
    if PurePosixPath(pattern).is_absolute() or any(part in ("", ".", "..") for part in pattern.split("/")) or "\\" in pattern:
        raise FlurryError(f"Exclusion pattern {shown(pattern)} must be a normalized workspace-relative path (no leading '/', '.', '..' or backslash)")
    return pattern


def _table(path: Path) -> dict[str, object]:
    if not path.exists() and not path.is_symlink():
        return {}
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise FlurryError(f"Cannot read configuration {path}: {error}") from error
    allowed = {"version", "exclude", "repositories", "gitlab_hosts"}
    if set(data) - allowed:
        raise FlurryError(f"Unknown configuration keys in {path}: {', '.join(sorted(set(data) - allowed))}")
    if "version" in data and (type(data["version"]) is not int or data["version"] != 1):
        raise FlurryError(f"Unsupported configuration version {data['version']!r} in {path}; this Flurry reads version 1")
    for key in ("exclude", "gitlab_hosts"):
        if key in data and (not isinstance(data[key], list) or not all(isinstance(item, str) for item in data[key])):
            raise FlurryError(f"{key} must be an array of strings in {path}")
    repositories = data.get("repositories", {})
    if not isinstance(repositories, dict):
        raise FlurryError(f"repositories must be a table in {path}")
    known = {"path", "rebase_onto", "push_remote", "push_ref", "source"}
    for name, settings in repositories.items():
        with error_context(f"{path}: repositories.{shown_url(name) if isinstance(name, str) else name}"):
            _value(name, "repository name")
            if not isinstance(settings, dict):
                raise FlurryError(f"expected a table of settings, got {shown(settings)}")
            if set(settings) - known:
                raise FlurryError(f"unknown settings {', '.join(sorted(set(settings) - known))}; known: {', '.join(sorted(known))}")
            for key, value in settings.items():
                if key == "source":
                    if not isinstance(value, (dict, str)):
                        raise FlurryError(f"source must be a flake reference or an attribute set, got {shown(value)}")
                else:
                    _value(value, key)
    return data


def init_config(root: Path, excludes: tuple[str, ...]) -> Path:
    root = root.resolve()
    if not root.is_dir():
        raise FlurryError(f"Workspace root is not a directory: {root}")
    patterns = list(dict.fromkeys(_exclude(value) for value in excludes))
    document = (
        "version = 1\n"
        f"exclude = {json.dumps(patterns, ensure_ascii=False)}\n"
        "gitlab_hosts = []\n"
        "\n"
        "# Put machine-local repository overrides in flurry.local.toml.\n"
        "# Exclusions from both files and --exclude flags are additive.\n"
    )
    content = document.encode("utf-8")
    tomllib.loads(document)
    path = root / "flurry.toml"
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError as error:
        raise FlurryError(f"Refusing to overwrite existing configuration: {path}") from error
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as error:
        raise FlurryError(f"Cannot finish writing configuration {path}: {error}; an incomplete file may remain, inspect it before retrying") from error
    return path


def load_config(root: Path, extra_excludes: tuple[str, ...]) -> Config:
    root = root.resolve()
    if not root.is_dir():
        raise FlurryError(f"Workspace root is not a directory: {root}")
    tables = {root / name: _table(root / name) for name in CONFIG_FILES}
    patterns: list[str] = []
    for origin, values in (*((str(file), table.get("exclude", [])) for file, table in tables.items()), ("--exclude", extra_excludes)):
        with error_context(origin):
            patterns.extend(_exclude(value) for value in values)
    excludes = tuple(dict.fromkeys(patterns))
    repositories: dict[str, dict[str, object]] = {}
    # For errors found only after the overlay: the file that wrote each setting, and the one that introduced each table.
    written: dict[str, dict[str, Path]] = {}
    introduced: dict[str, Path] = {}
    for file, table in tables.items():
        for name, settings in table.get("repositories", {}).items():
            repositories[name] = repositories.get(name, {}) | settings
            written.setdefault(name, {}).update(dict.fromkeys(settings, file))
            introduced.setdefault(name, file)

    def origin(name: str, setting: str) -> Path:
        # A path that no file states is the table's name, which is as old as the table.
        return written[name].get(setting, introduced[name])

    configured: list[RepoSettings] = []
    paths: dict[Path, str] = {}
    for name, settings in sorted(repositories.items()):
        with error_context(f"{origin(name, 'path')}: repositories.{name}"):
            path = (root / settings.get("path", name)).resolve()
            if not path.is_relative_to(root) or path == root:
                raise FlurryError(f"path {shown(settings.get('path', name))} escapes workspace children: it resolves to {path}")
            if path in paths:
                raise FlurryError(f"path {path} is already configured as repositories.{paths[path]} in {origin(paths[path], 'path')}")
            paths[path] = name
        with error_context(f"{origin(name, 'source')}: repositories.{name}"):
            source = parse_source(settings["source"], root) if "source" in settings else None
            if "source" in settings and source is None:
                raise FlurryError(f"source {describe(settings['source'])} is not a Git source")
        configured.append(RepoSettings(name, path, settings.get("rebase_onto"), settings.get("push_remote"), settings.get("push_ref"), source))
    hosts: list[str] = []
    file = next((file for file in reversed(tables) if "gitlab_hosts" in tables[file]), root / CONFIG_FILES[0])
    for value in tables[file].get("gitlab_hosts", []):
        with error_context(f"{file}: gitlab_hosts entry {shown(value)}"):
            source = parse_source({"type": "gitlab", "owner": "validation", "repo": "validation", "host": value}, root)
        hosts.append(source.host)
    return Config(root, excludes, tuple(configured), tuple(dict.fromkeys(hosts)))


def _optional(runner: Runner, path: Path, *arguments: str) -> str | None:
    """Output of a Git query that may have no answer (no upstream, no origin, detached HEAD)."""
    result = runner.call(["git", "-C", str(path), "-c", "submodule.recurse=false", *arguments], None, None, {}, False)
    if result.returncode:
        return None
    return result.stdout.decode(errors="surrogateescape").strip() or None


def _symbolic_head(runner: Runner, path: Path, name: str) -> str | None:
    with error_context(f"{name}: failed to look up reference for HEAD in {path}"):
        argv = runner.git_command(path, "symbolic-ref", "--quiet", "HEAD")
        symbolic = runner.call(argv, None, None, {}, False)
        if symbolic.returncode == 1:
            return None
        if symbolic.returncode:
            raise runner.failure(argv, None, symbolic)
        ref = os.fsdecode(symbolic.stdout).removesuffix("\n")
        if not ref.startswith("refs/heads/"):
            raise FlurryError(f"HEAD points outside refs/heads/: {ref!r}")
        return ref


def _checkout_head(runner: Runner, path: Path, name: str, excluded: bool, ref: str | None) -> tuple[str | None, str | None]:
    if ref is None:
        return None, runner.git_text(path, "rev-parse", "--verify", "HEAD")
    # Unlike rev-parse HEAD, an exact ref lookup cannot resolve an unborn branch to another ref named HEAD.
    branch = ref.removeprefix("refs/heads/")
    with error_context(f"{name}: failed to look up reference {ref!r} in {path}"):
        argv = runner.git_command(path, "for-each-ref", "--format=%(refname)%00%(objectname)", "--", ref)
        refs = runner.call(argv, None, None, {}, True)
        if refs.stderr:
            raise FlurryError(os.fsdecode(refs.stderr).removesuffix("\n"))
        for row in os.fsdecode(refs.stdout).split("\n"):
            actual, _, head = row.partition("\0")
            if actual == ref:
                short = os.fsdecode(runner.git(path, "symbolic-ref", "--short", "HEAD")).removesuffix("\n")
                return short, head
    if excluded:
        return branch, None
    raise FlurryError(f"{name}: {branch} has no commits in {path}; exclude this checkout or create its first commit before syncing")


def _repository(config: Config, path: Path, settings: RepoSettings, runner: Runner,
                contexts: dict[Path, Context] | None) -> Repository:
    relative = os.path.relpath(path, config.root).replace(os.sep, "/")
    excluded = any(fnmatch.fnmatchcase(relative, pattern) for pattern in config.excludes)
    context = Context.inspect(path, runner) if contexts is not None and not excluded else None
    metadata = runner.call(["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir",
                            "HEAD", "HEAD^{tree}", *REFS, "@{upstream}", "--abbrev-ref", "HEAD"], None, None, {}, False)
    fields = os.fsdecode(metadata.stdout).removesuffix("\n").split("\n")
    checkout_refs = None
    observed = CheckoutRefs.parse(tuple(fields[2:-2]))
    ref = _symbolic_head(runner, path, settings.name)
    if (not metadata.returncode and observed is not None and fields[-2].startswith("refs/remotes/")
            and observed.branch == ref == "refs/heads/" + fields[-1]):
        top, common_dir = Path(fields[0]).resolve(), Path(fields[1]).resolve()
        head, upstream, branch = observed.head, fields[-2], fields[-1]
        checkout_refs = observed
    else:
        top = Path(runner.git_text(path, "rev-parse", "--show-toplevel")).resolve()
        common_dir = Path(runner.git_text(path, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
        branch, head = _checkout_head(runner, path, settings.name, excluded, ref)
        upstream = _optional(runner, path, "rev-parse", "--symbolic-full-name", "@{upstream}")
    if top != path:
        raise FlurryError(f"{settings.name}: {path} is not a checkout root; Git places it inside {top}")
    origin = _optional(runner, path, "remote", "get-url", "origin")
    if context is not None and contexts is not None:
        if not context.config_matches(runner):
            raise FlurryError(f"{settings.name}: Git configuration of {path} changed during repository discovery")
        if checkout_refs is not None:
            contexts[path] = context
    return Repository(settings.name, path, common_dir, branch, head, origin, upstream, excluded, settings, checkout_refs)


def discover(config: Config, runner: Runner, *, verified: dict[Path, Repository] | None = None, contexts: dict[Path, Context] | None = None,
             declarations: dict[Path, tuple[Input, ...]] | None = None, nix: Nix | None = None,
             declaration_roots: Mapping[Path, Path] | None = None) -> tuple[Repository, ...]:
    roots = {} if declaration_roots is None else declaration_roots
    configured = {settings.path.resolve(): settings for settings in config.repositories}
    candidates: dict[Path, RepoSettings] = dict(configured)
    for child in sorted(config.root.iterdir()):
        if child.is_dir() and (child / ".git").exists():
            path = child.resolve()
            if not path.is_relative_to(config.root) or path == config.root:
                raise FlurryError(f"Repository alias escapes workspace: {child} resolves to {path}, outside {config.root}")
            if path not in candidates:
                candidates[path] = RepoSettings(path.relative_to(config.root).as_posix(), path)
    examined: set[Path] = set()
    pending = list(candidates)
    while pending:
        path = pending.pop(0)
        if path in examined:
            continue
        examined.add(path)
        if not (path / ".git").exists():
            raise FlurryError(f"Configured path is not an initialized Git checkout (no .git): {path}")
        modules = path / ".gitmodules"
        if not modules.is_file():
            continue
        argv = ["git", "config", "--null", "--file", str(modules), "--get-regexp", r"^submodule\..*\.path$"]
        result = runner.call(argv, None, None, {}, False)
        if result.returncode not in (0, 1):
            with error_context(f"Cannot inspect submodules of {path}"):
                raise runner.failure(argv, None, result)
        for record in result.stdout.decode(errors="surrogateescape").split("\0"):
            if not record:
                continue
            key, separator, value = record.partition("\n")
            if not separator or not value:
                raise FlurryError(f"Malformed submodule path for {key} in {modules}")
            relative = PurePosixPath(value)
            if relative.is_absolute() or ".." in relative.parts:
                raise FlurryError(f"Submodule path {value!r} ({key} in {modules}) escapes its repository")
            child = (path / value).resolve()
            if not child.is_relative_to(path):
                raise FlurryError(f"Submodule path {value!r} ({key} in {modules}) resolves to {child}, outside its repository")
            if (child / ".git").exists() and child not in candidates:
                try:
                    name = child.relative_to(config.root).as_posix()
                except ValueError:
                    name = candidates[path].name + "/" + value
                candidates[child] = RepoSettings(name, child)
                pending.append(child)
    found: list[Repository] = []
    all_repositories: list[Repository] = []
    for path, settings in sorted(candidates.items(), key=lambda pair: pair[1].name):
        enrolled = path in configured or (roots.get(path, path) / "flake.nix").is_file()
        repository = (verified or {}).get(path) or _repository(config, path, settings, runner, contexts if enrolled else None)
        all_repositories.append(repository)
        if enrolled or repository.excluded:
            found.append(repository)
    identities: set[str] = set()
    if len(found) < len(all_repositories):
        nix = nix or Nix(runner)
        for repository in found:
            flake = roots.get(repository.path, repository.path)
            if not repository.excluded and (flake / "flake.nix").is_file():
                items = nix.inputs(flake, base=repository.settings.path)
                if declarations is not None:
                    declarations[flake] = items
                identities.update(item.source.repository_id for item in items if item.source is not None)
    for repository in all_repositories:
        if repository not in found and provider_identities(repository) & identities:
            found.append(repository)
    names: dict[str, Path] = {}
    for repository in found:
        if repository.name in names:
            raise FlurryError(f"Duplicate repository name {repository.name!r}: {names[repository.name]} and {repository.path}")
        names[repository.name] = repository.path
    return tuple(sorted(found, key=lambda repository: repository.name))


def provider_identities(repository: Repository) -> frozenset[str]:
    identities = {repository.settings.path.resolve().as_uri()}
    if repository.settings.source is not None:
        identities.add(repository.settings.source.repository_id)
    if repository.origin is not None:
        with error_context(f"{repository.name}: origin"):
            origin = parse_source(repository.origin, repository.settings.path)
        if origin is not None:
            identities.add(origin.repository_id)
    return frozenset(identities)


def build_graph(repositories: tuple[Repository, ...], nix: Nix, *, declarations: dict[Path, tuple[Input, ...]] | None = None) -> WorkspaceGraph:
    providers: dict[str, list[Repository]] = {}
    for repository in repositories:
        for identity in provider_identities(repository):
            providers.setdefault(identity, []).append(repository)
    edges: list[Edge] = []
    for consumer in repositories:
        if consumer.excluded or not (consumer.path / "flake.nix").is_file():
            continue
        items = declarations.get(consumer.path) if declarations is not None else None
        if items is None:
            items = nix.inputs(consumer.path, base=consumer.settings.path)
            if declarations is not None:
                declarations[consumer.path] = items
        for item in items:
            if item.source is None:
                continue
            choices = providers.get(item.source.repository_id, [])
            if not choices:
                continue
            if item.source.ref is not None and len(choices) > 1:
                branch = item.source.ref.removeprefix("refs/heads/")
                matching = [provider for provider in choices if provider.branch == branch]
                if len(matching) == 1:
                    choices = matching
            included = [provider for provider in choices if not provider.excluded]
            if len(included) == 1:
                choices = included
            if len(choices) != 1:
                raise FlurryError(f"Ambiguous providers for {consumer.name}/{item.name} ({item.source.repository_id}): "
                                  + ", ".join(f"{provider.name} on {provider.branch or 'a detached HEAD'}" for provider in choices)
                                  + "; exclude all but one checkout or give the input a ref that names one branch")
            provider = choices[0]
            if item.source.directory:
                raise FlurryError(f"Unsupported subflake dependency {consumer.name}/{item.name}: dir={item.source.directory} of {provider.name}")
            if provider.common_dir == consumer.common_dir:
                raise FlurryError(f"Unsupported same-repository input: {consumer.name}/{item.name} is supplied by {provider.name}, "
                                  f"which shares the Git storage {consumer.common_dir}")
            edges.append(Edge(consumer, provider, item))
    selected = tuple(repository for repository in repositories if not repository.excluded)
    dependencies = {repository: [] for repository in selected}
    for edge in edges:
        if not edge.provider.excluded and not edge.input.fixed:
            dependencies[edge.consumer].append(edge)
    order: list[Repository] = []
    visited: set[Repository] = set()
    visiting: list[Repository] = []
    trail: list[Edge] = []

    def visit(repository: Repository) -> None:
        if repository in visited:
            return
        if repository in visiting:
            start = visiting.index(repository)
            cycle = trail[start:]
            raise FlurryError("Mutable publication cycle: " + " -> ".join(f"{edge.consumer.name}/{edge.input.name} => {edge.provider.name}" for edge in cycle)
                              + "; pin one of these inputs to a revision or exclude a checkout")
        visiting.append(repository)
        for edge in sorted(dependencies[repository], key=lambda edge: (edge.provider.name, edge.input.name)):
            trail.append(edge)
            visit(edge.provider)
            trail.pop()
        visiting.pop()
        visited.add(repository)
        order.append(repository)

    for repository in sorted(selected, key=lambda repository: repository.name):
        visit(repository)
    return WorkspaceGraph(tuple(order), tuple(edges))
