from __future__ import annotations

import os
import re
import shlex
import signal
import subprocess
import tempfile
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
    """Remove URL credentials: all user information of HTTP(S) URLs, the password of any other URL."""
    text = re.sub(r"(https?://)[^\s/@]+@", r"\1[redacted]@", text, flags=re.IGNORECASE)
    return re.sub(r"([a-z][a-z0-9+.-]*://[^\s/@:]*):[^\s/@]+@", r"\1:[redacted]@", text, flags=re.IGNORECASE)


def printable(text: str) -> str:
    """Text that is safe to print: control characters as escapes."""
    return "".join(char if char.isprintable() else ascii(char)[1:-1] for char in text)


def command_line(args: Sequence[str], cwd: Path | None) -> str:
    """A command for display: shell-quoted, without credentials, control characters as escapes.

    It can be pasted into a shell exactly when no argument holds a control character.
    """
    command = shlex.join([redact(arg) for arg in args])
    if cwd is not None:
        command = f"cd {shlex.quote(redact(str(cwd)))} && {command}"
    return printable(command)


def reproduction(args: Sequence[str], cwd: Path | None) -> str:
    """The line of an error message that names the command, saying so when it cannot be pasted as it stands."""
    command = command_line(args, cwd)
    exact = all(arg.isprintable() for arg in args) and (cwd is None or str(cwd).isprintable())
    return f"  command: {command}" if exact else f"  command (control characters shown as escapes): {command}"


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
                raise FlurryError(redact(f"Cannot execute {args[0]}: {error}") + "\n" + reproduction(args, cwd)) from error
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
                                  + reproduction(args, cwd)) from error
            result = Result(stdout, stderr, process.returncode)
            outcome = f"exit {result.returncode}"
        finally:
            self._finished(args, cwd, started, command_id if trace is not None else None, outcome)
        if check and result.returncode:
            raise self.failure(args, cwd, result)
        return result

    def background(self, commands: Sequence[Sequence[str]], limit: int) -> Background:
        """Start commands that only read, at most `limit` at a time, to collect their results later."""
        return Background(self, [list(command) for command in commands], limit)

    def slowest(self, limit: int, at_least: float) -> tuple[Timing, ...]:
        """The commands that ran longest so far, among those that took `at_least` seconds."""
        with self._trace_lock:
            slow = [timing for timing in self._timings if timing.seconds >= at_least]
        return tuple(sorted(slow, key=lambda timing: timing.seconds, reverse=True)[:limit])

    @staticmethod
    def failure(args: Sequence[str], cwd: Path | None, result: Result) -> FlurryError:
        """The error for a command that ended with a status its caller does not accept."""
        output = (result.stderr.strip() or result.stdout.strip()).decode(errors="replace")
        return FlurryError(redact(f"{args[0]} failed ({result.returncode}): {output or 'no output'}") + "\n" + reproduction(args, cwd))

    def _finished(self, args: Sequence[str], cwd: Path | None, started: float, command_id: int | None, outcome: str) -> None:
        elapsed = monotonic() - started
        with self._trace_lock:
            self._timings.append(Timing(elapsed, tuple(args), cwd))
            if command_id is not None and self._trace is not None:
                self._trace(f"[cmd {command_id}] {outcome} in {elapsed:.3f}s")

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

    @staticmethod
    def git_command(repo: Path, *args: str) -> list[str]:
        return ["git", "-C", os.fspath(repo), *GIT_ISOLATION, *args]

    def git(self, repo: Path, *args: str) -> bytes:
        return self.run(self.git_command(repo, *args), None)

    def git_text(self, repo: Path, *args: str) -> str:
        return self.git(repo, *args).decode(errors="surrogateescape").strip()

    def git_status(self, repo: Path, *args: str, allowed: tuple[int, ...]) -> int:
        """Exit status of a Git query whose statuses carry an answer; any other status is an error."""
        argv = self.git_command(repo, *args)
        result = self.call(argv, None, None, {}, False)
        if result.returncode not in allowed:
            raise self.failure(argv, None, result)
        return result.returncode


@dataclass
class _Started:
    process: subprocess.Popen[bytes]
    output: tuple[tempfile._TemporaryFileWrapper, tempfile._TemporaryFileWrapper]
    started: float
    command_id: int | None


class Background:
    """Commands that run while their starter does something else.

    They belong to the thread that started them: leaving the block for any reason, Ctrl-C included,
    stops whatever still runs, as an interrupted foreground command is stopped.
    """

    def __init__(self, runner: Runner, commands: list[list[str]], limit: int):
        self._runner = runner
        self._commands = commands
        self._limit = limit
        self._running: dict[int, _Started] = {}
        self._results: dict[int, Result] = {}

    def __enter__(self) -> Background:
        try:
            self._start()
        except BaseException:
            self._stop()
            raise
        return self

    def __exit__(self, *_: object) -> None:
        self._stop()

    def _start(self) -> None:
        runner = self._runner
        while len(self._running) < self._limit and len(self._running) + len(self._results) < len(self._commands):
            index = len(self._running) + len(self._results)
            args = self._commands[index]
            command_id = None
            if runner._trace is not None:
                with runner._trace_lock:
                    command_id = next(runner._trace_ids)
                    runner._trace(f"[cmd {command_id}] start: {command_line(args, None)}")
            output = (tempfile.TemporaryFile(), tempfile.TemporaryFile())
            started = monotonic()
            try:
                process = subprocess.Popen(args, env=runner.environment | {"GIT_TERMINAL_PROMPT": "0"}, stdin=subprocess.DEVNULL,
                                           stdout=output[0], stderr=output[1], start_new_session=True)
            except OSError as error:
                for stream in output:
                    stream.close()
                runner._finished(args, None, started, command_id, "launch failed")
                raise FlurryError(redact(f"Cannot execute {args[0]}: {error}") + "\n" + reproduction(args, None)) from error
            self._running[index] = _Started(process, output, started, command_id)

    def _collect(self, index: int, outcome: str | None) -> None:
        item = self._running.pop(index)
        streams = []
        for stream in item.output:
            stream.seek(0)
            streams.append(stream.read())
            stream.close()
        self._results[index] = Result(streams[0], streams[1], item.process.returncode)
        self._runner._finished(self._commands[index], None, item.started, item.command_id, outcome or f"exit {item.process.returncode}")

    def _stop(self) -> None:
        for index, item in list(self._running.items()):
            if item.process.poll() is None:
                try:
                    os.killpg(item.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            item.process.wait()
            self._collect(index, "stopped")

    def results(self) -> list[Result]:
        """Every command's result, in the order given; a command is not an error here, whatever its status."""
        while self._running:
            index = min(self._running)
            item = self._running[index]
            try:
                item.process.wait(max(0.0, item.started + self._runner.timeout - monotonic()))
            except subprocess.TimeoutExpired as error:
                args = self._commands[index]
                self._stop()
                raise FlurryError(f"{args[0]} timed out after {self._runner.timeout:g} seconds (--timeout); its process group was stopped\n"
                                  + reproduction(args, None)) from error
            self._collect(index, None)
            self._start()
        return [self._results[index] for index in range(len(self._commands))]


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


def advertisement_query(url: str, ref: str) -> tuple[str, ...]:
    """Git arguments of the one round trip that reads a remote's default branch and the tip of `ref`."""
    return "ls-remote", "--symref", "--", url, "HEAD", ref


def remote_advertisement(runner: Runner, repo: Path, url: str, ref: str) -> Advertisement:
    return parse_advertisement(runner.git(repo, *advertisement_query(url, ref)), url, ref)


def parse_advertisement(output: bytes, url: str, ref: str) -> Advertisement:
    exact_ref = os.fsencode(ref)
    # Git matches patterns against trailing path components: other refs can end in /HEAD or /<ref>.
    suffixes = (b"/HEAD", b"/" + exact_ref)
    default = tip = None
    for row in output.splitlines(keepends=True):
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
