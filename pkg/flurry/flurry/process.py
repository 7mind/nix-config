from __future__ import annotations

import os
import re
import shlex
import signal
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from threading import Lock
from time import monotonic


GIT_ROUTING_VARIABLES = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_NAMESPACE",
)
# Git behaviour that must not depend on the user's configuration in any repository Flurry inspects.
GIT_ISOLATION = ("-c", "submodule.recurse=false", "-c", "core.hooksPath=/dev/null")


class FlurryError(Exception):
    pass


@contextmanager
def error_context(subject: str) -> Iterator[None]:
    """Name the repository, step or file a failure belongs to, unless the failure already does."""
    try:
        yield
    except FlurryError as error:
        message = str(error)
        if not message.startswith(f"{subject}: "):
            error.args = (f"{subject}: {message}",)
        raise


def redact(text: str) -> str:
    return re.sub(r"(https?://)[^\s/@]+@", r"\1[redacted]@", text, flags=re.IGNORECASE)


def command_line(args: Sequence[str], cwd: Path | None) -> str:
    """A command as it can be pasted into a shell, with credentials and control characters removed."""
    command = shlex.join([redact(arg) for arg in args])
    if cwd is not None:
        command = f"cd {shlex.quote(redact(str(cwd)))} && {command}"
    return "".join(char if char.isprintable() else ascii(char)[1:-1] for char in command)


@dataclass(frozen=True)
class Result:
    stdout: bytes
    stderr: bytes
    returncode: int


@dataclass(frozen=True)
class Timing:
    """How long one command ran."""
    seconds: float
    args: tuple[str, ...]
    cwd: Path | None


@dataclass(frozen=True)
class Advertisement:
    """What a remote reported at one moment: the branch its HEAD names and the tip of one ref."""
    default_branch: str | None
    tip: str | None


class Runner:
    def __init__(self, environment: Mapping[str, str], timeout: float, *, trace: Callable[[str], None] | None = None):
        self.environment = dict(environment)
        conflicts = sorted(key for key in GIT_ROUTING_VARIABLES if self.environment.get(key))
        if conflicts:
            raise FlurryError("Ambient Git routing/configuration overrides would redirect workspace operations; unset "
                              + ", ".join(conflicts))
        self.timeout = timeout
        self._trace = trace
        self._valid_branches: set[str] = set()
        self._trace_ids = count(1)
        self._trace_lock = Lock()
        self._timings: list[Timing] = []

    def call(
        self,
        args: Sequence[str],
        cwd: Path | None,
        input_data: bytes | None,
        extra_env: Mapping[str, str],
        check: bool,
    ) -> Result:
        env = self.environment | dict(extra_env) | {"GIT_TERMINAL_PROMPT": "0"}
        trace = self._trace
        if trace is not None:
            with self._trace_lock:
                command_id = next(self._trace_ids)
                trace(f"[cmd {command_id}] start: {command_line(args, cwd)}")
        started = monotonic()
        outcome = "aborted"
        try:
            try:
                process = subprocess.Popen(
                    list(args), cwd=cwd, env=env, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                )
            except OSError as error:
                outcome = "launch failed"
                raise FlurryError(redact(f"Cannot execute {args[0]}: {error}\n  command: {command_line(args, cwd)}")) from error
            try:
                stdout, stderr = process.communicate(input_data, timeout=self.timeout)
            except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
                outcome = "interrupted" if isinstance(error, KeyboardInterrupt) else "timed out"
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.communicate()
                if isinstance(error, KeyboardInterrupt):
                    raise
                raise FlurryError(f"{args[0]} timed out after {self.timeout:g} seconds (--timeout); its process group was stopped\n"
                                  f"  command: {command_line(args, cwd)}") from error
            result = Result(stdout, stderr, process.returncode)
            outcome = f"exit {result.returncode}"
        finally:
            elapsed = monotonic() - started
            with self._trace_lock:
                self._timings.append(Timing(elapsed, tuple(args), cwd))
                if trace is not None:
                    trace(f"[cmd {command_id}] {outcome} in {elapsed:.3f}s")
        if check and result.returncode:
            raise self.failure(args, cwd, result)
        return result

    def slowest(self, limit: int, at_least: float) -> tuple[Timing, ...]:
        """The commands that ran longest so far, among those that took `at_least` seconds."""
        with self._trace_lock:
            slow = [timing for timing in self._timings if timing.seconds >= at_least]
        return tuple(sorted(slow, key=lambda timing: timing.seconds, reverse=True)[:limit])

    @staticmethod
    def failure(args: Sequence[str], cwd: Path | None, result: Result) -> FlurryError:
        """The error for a command that ended with a status its caller does not accept."""
        output = (result.stderr.strip() or result.stdout.strip()).decode(errors="replace")
        return FlurryError(redact(f"{args[0]} failed ({result.returncode}): {output or 'no output'}\n"
                                  f"  command: {command_line(args, cwd)}"))

    def run(self, args: Sequence[str], cwd: Path | None) -> bytes:
        return self.call(args, cwd, None, {}, True).stdout

    def text(self, args: Sequence[str], cwd: Path | None) -> str:
        return self.run(args, cwd).decode(errors="surrogateescape").strip()

    def git_path(self, repo: Path, *args: str) -> Path:
        # Native configuration matters when resolving source core.hooksPath.
        data = self.run(["git", "-C", os.fspath(repo), "rev-parse", *args], None)
        if not data.endswith(b"\n"):
            raise FlurryError(f"Git printed no path for rev-parse {shlex.join(args)} in {repo}")
        path = Path(os.fsdecode(data[:-1]))
        # --path-format=absolute canonicalizes leaf symlinks, hiding unsafe metadata writes.
        return path if path.is_absolute() else repo.absolute() / path

    def check_branch(self, repo: Path, ref: str) -> None:
        if not ref.startswith('refs/heads/'):
            raise FlurryError(f'Not a branch ref (refs/heads/...): {ref!r}')
        if ref not in self._valid_branches:
            self.git(repo, 'check-ref-format', ref)
            self._valid_branches.add(ref)

    def git(self, repo: Path, *args: str) -> bytes:
        return self.run(["git", "-C", os.fspath(repo), *GIT_ISOLATION, *args], None)

    def git_text(self, repo: Path, *args: str) -> str:
        return self.git(repo, *args).decode(errors="surrogateescape").strip()

    def git_status(self, repo: Path, *args: str, allowed: tuple[int, ...]) -> int:
        """Exit status of a Git query whose statuses carry an answer; any other status is an error."""
        argv = ["git", "-C", os.fspath(repo), *GIT_ISOLATION, *args]
        result = self.call(argv, None, None, {}, False)
        if result.returncode not in allowed:
            raise self.failure(argv, None, result)
        return result.returncode


OBJECT_ID = rb"[0-9a-f]{40}|[0-9a-f]{64}"
REF_NAME = rb"[^\x00-\x20\x7f]+"


def _malformed(url: str, ref: str, row: bytes) -> FlurryError:
    return FlurryError(redact(f"Malformed/ambiguous remote ref response for {ref} at {url}: {row!r}"))


def remote_head(runner: Runner, repo: Path, url: str, ref: str) -> str | None:
    exact_ref = os.fsencode(ref)
    head = None
    for row in runner.git(repo, "ls-remote", "--refs", "--", url, ref).splitlines(keepends=True):
        match = re.fullmatch(rb"(" + OBJECT_ID + rb")\t(refs/" + REF_NAME + rb")\n", row)
        if match is None or not match[1].strip(b"0"):
            raise _malformed(url, ref, row)
        if match[2] == exact_ref:
            if head is not None:
                raise _malformed(url, ref, row)
            head = match[1].decode("ascii")
        elif not match[2].endswith(b"/" + exact_ref):
            raise _malformed(url, ref, row)
    return head


def remote_advertisement(runner: Runner, repo: Path, url: str, ref: str) -> Advertisement:
    """One round trip for the remote's default branch and the tip of `ref`."""
    exact_ref = os.fsencode(ref)
    # Git matches patterns against trailing path components: other refs can end in /HEAD or /<ref>.
    suffixes = (b"/HEAD", b"/" + exact_ref)
    default = tip = None
    for row in runner.git(repo, "ls-remote", "--symref", "--", url, "HEAD", ref).splitlines(keepends=True):
        symbolic = re.fullmatch(rb"ref: (" + REF_NAME + rb")\t(" + REF_NAME + rb")\n", row)
        if symbolic is not None:
            if symbolic[2] == b"HEAD":
                if default is not None:
                    raise _malformed(url, ref, row)
                default = os.fsdecode(symbolic[1])
            elif not symbolic[2].endswith(suffixes):
                raise _malformed(url, ref, row)
            continue
        match = re.fullmatch(rb"(" + OBJECT_ID + rb")\t(" + REF_NAME + rb")\n", row)
        if match is None or not match[1].strip(b"0"):
            raise _malformed(url, ref, row)
        name = match[2].removesuffix(b"^{}")
        if name == exact_ref:
            if tip is not None or match[2] != name:
                raise _malformed(url, ref, row)
            tip = match[1].decode("ascii")
        elif name != b"HEAD" and not name.endswith(suffixes):
            raise _malformed(url, ref, row)
    return Advertisement(default, tip)
