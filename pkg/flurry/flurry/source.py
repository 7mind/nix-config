from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TypeGuard
from urllib.parse import parse_qs, parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

from .process import FlurryError, error_context, printable, shown_url

# What Nix fetches without Git: these never name a workspace provider.
NON_GIT_TYPES = ("path", "tarball", "file", "hg", "mercurial", "sourcehut")
NON_GIT_SCHEMES = ("path", "tarball", "http", "sourcehut", "mercurial",
                   "file+http", "file+https", "file+file", "tarball+http", "tarball+https", "tarball+file",
                   "hg+http", "hg+https", "hg+ssh", "hg+file")


@dataclass(frozen=True)
class Source:
    repository_id: str
    url: str
    clone_url: str | None
    host: str | None
    project: str | None
    ref: str | None
    rev: str | None
    directory: str
    flake: bool

    def at_revision(self, revision: str) -> str:
        if not is_full_revision(revision):
            raise FlurryError(f"Expected a full Git revision to pin {self.url}, got {revision!r}")
        base, _, query = self.url.partition("?")
        parameters = dict(parse_qsl(query))
        if base.startswith(("github:", "gitlab:")):
            # Hosted fetchers accept a ref or a revision; Git can use both.
            parameters.pop("ref", None)
        return base + "?" + urlencode(parameters | {"rev": revision}, quote_via=quote)


def is_full_revision(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value) is not None


def shown(value: object) -> str:
    """A value quoted for a message; a string is read as a possible URL and loses its credentials."""
    return repr(shown_url(value) if isinstance(value, str) else value)


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value or value.startswith("-") or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise FlurryError(f"Invalid {label} {shown(value)}: expected a non-empty string without control characters or a leading '-'")
    return value


def _ref(value: object) -> str:
    ref = _text(value, "source ref")
    if any(c.isspace() for c in ref) or any(c in ref for c in "~^:?*[\\") or ".." in ref or "@{" in ref:
        raise FlurryError(f"Invalid source ref {shown(ref)}")
    return ref


def _user(value: str | None) -> str:
    if value is None:
        return ""
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", value):
        raise FlurryError(f"Invalid SSH username {shown(value)}")
    return value + "@"


def _directory(value: object) -> str:
    if value in (None, ""):
        return ""
    text = _text(value, "source directory")
    path = PurePosixPath(text)
    if path.is_absolute() or ".." in path.parts or "\\" in text:
        raise FlurryError(f"Source directory {shown(text)} must stay inside its repository")
    return path.as_posix() if path.as_posix() != "." else ""


def _host(value: object) -> str:
    host = _text(value, "source host").lower()
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::[0-9]+)?", host):
        raise FlurryError(f"Invalid source host {shown(host)}")
    return host


def _project(value: str) -> str:
    project = unquote(value).strip("/")
    if project.endswith(".git"):
        project = project[:-4]
    if not project or any(part in ("", ".", "..") or part.startswith("-") for part in project.split("/")) or any(c.isspace() for c in project) or any(c in project for c in "\\?#@:"):
        raise FlurryError(f"Invalid Git project path {shown(project)}")
    _text(project, "Git project path")
    return project


def describe(value: object) -> str:
    """A source as its owner wrote it, for an error message: without credentials, control characters as escapes."""
    if isinstance(value, Mapping):
        return printable("{" + ", ".join(f"{key} = {shown(item)}" for key, item in sorted(value.items())) + "}")
    return printable(shown_url(value) if isinstance(value, str) else str(value))


def parse_source(value: str | Mapping[str, object], base: Path) -> Source | None:
    """Normalize Git identities without discarding declared ref/revision constraints.

    None means a source that Nix fetches without Git. Every refusal names the source.
    """
    with error_context(f"source {describe(value)}"):
        return _parse(value, base)


def _parse(value: str | Mapping[str, object], base: Path) -> Source | None:
    attributes: dict[str, object]
    if isinstance(value, str):
        attributes = {"url": value}
    elif isinstance(value, Mapping):
        attributes = dict(value)
    else:
        raise FlurryError(f"a source must be a URL or an attribute set, not {type(value).__name__}")
    allowed = {"type", "url", "owner", "repo", "host", "ref", "rev", "dir", "flake", "narHash", "lastModified", "revCount", "id", "path"}
    unknown = set(attributes) - allowed
    if unknown:
        raise FlurryError("Unsupported source attributes: " + ", ".join(sorted(unknown)))
    flake = attributes.get("flake", True)
    if not isinstance(flake, bool):
        raise FlurryError(f"Source attribute 'flake' must be a Boolean, got {flake!r}")
    kind = attributes.get("type")
    if kind == "indirect":
        raise FlurryError("Registry source resolution is unsupported; use an explicit Git source")
    if kind in NON_GIT_TYPES:
        return None
    if kind is not None and kind not in ("git", "github", "gitlab"):
        raise FlurryError(f"Unsupported source type: {shown(kind)}")
    if "url" not in attributes:
        if kind not in ("github", "gitlab"):
            raise FlurryError("a Git source needs a url, or type github/gitlab with owner and repo")
        owner = _text(attributes.get("owner"), "source owner")
        repo = _text(attributes.get("repo"), "source repository")
        raw = f"{kind}:{quote(owner, safe='')}/{quote(repo, safe='')}"
    else:
        raw = _text(attributes["url"], "source URL")
    if ":" not in raw or raw.startswith(("/", "./", "../")):
        local = (base / raw).resolve()
        if (local / ".git").exists() or ((local / "HEAD").is_file() and (local / "objects").is_dir()):
            raw = "git+" + local.as_uri()
    if any(c.isspace() for c in raw) or "\\" in raw:
        raise FlurryError("whitespace or a backslash in the source URL")
    try:
        parsed = urlsplit(raw)
    except ValueError as error:
        raise FlurryError(f"Malformed source URL: {error}") from error
    if parsed.scheme == "indirect":
        raise FlurryError("Registry source resolution is unsupported; use an explicit Git source")
    # Whatever fetches it: a URL that Flurry reads, prints or hands to Nix carries no secret. Without a scheme it is a path.
    if parsed.scheme and (parsed.password is not None or (parsed.username is not None and parsed.scheme.rpartition("+")[2] in ("http", "https"))):
        raise FlurryError("Credentials in source URLs are forbidden; use a credential helper or SSH")
    if parsed.scheme in NON_GIT_SCHEMES:
        return None
    if parsed.fragment:
        raise FlurryError(f"Source URL fragments are unsupported (#{parsed.fragment})")
    # Nix parses URL queries, not form data: a literal '+' is not a space.
    query = parse_qs(parsed.query.replace("+", "%2B"), keep_blank_values=True)
    unsupported = sorted(set(query) - {"ref", "rev", "dir", "host"}) + sorted(key for key, items in query.items() if len(items) != 1)
    if unsupported:
        raise FlurryError(f"Unsupported or repeated source URL parameter: {', '.join(dict.fromkeys(unsupported))}")
    fields = {key: items[0] for key, items in query.items()}
    for key in ("ref", "rev", "dir", "host"):
        if key in attributes:
            if key in fields and fields[key] != attributes[key]:
                raise FlurryError(f"Conflicting source {key}: {shown(fields[key])} in the URL, {shown(attributes[key])} as an attribute")
            fields[key] = attributes[key]
    ref = _ref(fields["ref"]) if "ref" in fields else None
    rev = _text(fields["rev"], "source revision") if "rev" in fields else None
    if rev is not None and not re.fullmatch(r"[0-9a-fA-F]{7,64}", rev):
        raise FlurryError(f"Source revision {shown(rev)} must be a hexadecimal commit identifier")
    directory = _directory(fields.get("dir"))
    host: str | None
    project: str | None
    if parsed.scheme in ("github", "gitlab"):
        transport = parsed.scheme
        if parsed.netloc or parsed.path.startswith("/"):
            raise FlurryError(f"a {transport}: source must use the owner/repository shorthand, not a // URL")
        parts = parsed.path.split("/")
        if len(parts) < 2:
            raise FlurryError(f"a {transport}: source requires owner/repository")
        project = _project("/".join(parts[:2]))
        if len(parts) > 2:
            suffix = unquote("/".join(parts[2:]))
            if ref is not None or rev is not None:
                raise FlurryError(f"Duplicate hosted source revision/ref: {shown(suffix)} in the path and a ref/rev parameter")
            if re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", suffix):
                rev = suffix
            else:
                ref = _ref(suffix)
        host = _host(fields.get("host", "github.com" if transport == "github" else "gitlab.com"))
        if transport == "github":
            project = project.lower()
        clone_url = f"https://{host}/{project}.git"
        owner, repo = project.rsplit("/", 1)
        normalized = f"{transport}:{quote(owner, safe='')}/{quote(repo, safe='')}"
        default_host = "github.com" if transport == "github" else "gitlab.com"
        parameters = {key: item for key, item in (("host", host if host != default_host else None), ("ref", ref), ("rev", rev), ("dir", directory or None)) if item is not None}
        url = normalized + ("?" + urlencode(parameters, quote_via=quote) if parameters else "")
        identity = f"{host}/{project}"
    else:
        scheme = parsed.scheme.removeprefix("git+")
        scp = re.fullmatch(r"(?:([A-Za-z0-9_.-]+)@)?([A-Za-z0-9.-]+):([^?#]+)", raw)
        if scheme not in ("https", "ssh", "file") and scp is not None and "://" not in raw:
            user, hostname, project_path = scp.groups()
            host = _host(hostname)
            project = _project(project_path)
            if host == "github.com":
                project = project.lower()
            clone_url = f"ssh://{_user(user)}{host}/{quote(project, safe='/')}.git"
            fetch_url = clone_url
        elif scheme in ("https", "ssh"):
            if not parsed.hostname:
                raise FlurryError("the Git URL has no host")
            try:
                port = parsed.port
            except ValueError as error:
                raise FlurryError(f"Invalid Git URL port: {error}") from error
            if port == (443 if scheme == "https" else 22):
                port = None
            host = _host(parsed.hostname + (f":{port}" if port else ""))
            project = _project(parsed.path)
            if host == "github.com":
                project = project.lower()
            authority = _user(parsed.username) + host
            clone_url = urlunsplit((scheme, authority, "/" + quote(project, safe="/") + ".git", "", ""))
            # The fetch endpoint need not accept the normalized clone URL (e.g. a .git suffix).
            fetch_url = urlunsplit((scheme, parsed.netloc, parsed.path, "", ""))
        elif scheme == "file":
            if parsed.netloc not in ("", "localhost"):
                raise FlurryError(f"a file Git source must be local, not on host {shown(parsed.netloc)}")
            local = Path(_text(unquote(parsed.path), "file Git path"))
            if not local.is_absolute():
                local = base / local
            clone_url = fetch_url = local.resolve().as_uri()
            host, project = None, None
        elif not parsed.scheme:
            if raw.startswith(("/", "./", "../")):
                return None
            raise FlurryError("Registry source resolution is unsupported; use an explicit Git source")
        else:
            raise FlurryError(f"Unsupported source URL scheme {parsed.scheme!r}: Flurry reads github:, gitlab:, git+https, git+ssh, "
                              "git+file, plain https/ssh and scp-like Git URLs, and skips path, tarball, file and Mercurial sources")
        if "host" in fields:
            raise FlurryError("the host parameter is only valid for github: and gitlab: sources")
        identity = f"{host}/{project}" if host is not None else clone_url
        parameters = {key: item for key, item in (("ref", ref), ("rev", rev), ("dir", directory or None)) if item is not None}
        url = "git+" + fetch_url + ("?" + urlencode(parameters, quote_via=quote) if parameters else "")
    return Source(identity, url, clone_url, host, project, ref, rev, directory, flake)
