#!/usr/bin/env python3
"""Route sign-in links and scheme callbacks between declared apps in one nslaunch profile."""

import argparse
from dataclasses import dataclass
import os
import re
import socket
import stat
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from nslaunch_status import active_apps


SOCKET_NAME = "nslaunch-link.sock"
DIRECTORY_PREFIX = "nslaunch-link-"
HOST_SOCKET = "NSLAUNCH_LINK_SOCKET"
LINK_URI = "NSLAUNCH_LINK_URI"
APP_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,23}$")
SLACK_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)*slack\.com")
ZOOM_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)*(?:zoom\.us|zoom\.com|zoomgov\.com)|accounts\.google\.com")
BACKENDS = ("ts", "wg", "nb", "ssh")
URI_LIMIT = 16384
IO_TIMEOUT = 2
POLL_INTERVAL = 0.2
PENDING_LIMIT = 4


@dataclass(frozen=True)
class LinkPolicy:
    schemes: tuple[str, ...]
    web_host: re.Pattern[str] | None
    case_sensitive_prefix: bool


POLICIES = {
    "slack-web": LinkPolicy(("https",), SLACK_HOST, False),
    "zoom-web": LinkPolicy(("https",), ZOOM_HOST, False),
    "slack-callback": LinkPolicy(("slack",), None, True),
    "zoom-callback": LinkPolicy(("zoommtg", "zoomus"), None, False),
}


@dataclass(frozen=True)
class LinkRoute:
    policy: str
    target: str


def callback_schemes(policies: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(scheme for name in policies if POLICIES[name].web_host is None
                               for scheme in POLICIES[name].schemes))


def parse_routes(spec: str) -> tuple[LinkRoute, ...]:
    routes: list[LinkRoute] = []
    seen: set[LinkRoute] = set()
    for item in spec.split(","):
        policy, sep, target = item.partition(":")
        if not sep or policy not in POLICIES or not APP_ID_PATTERN.fullmatch(target):
            raise ValueError(f"invalid link route: {item!r}")
        route = LinkRoute(policy, target)
        if route not in seen:
            seen.add(route)
            routes.append(route)
    if not routes:
        raise ValueError("at least one link route is required")
    return tuple(routes)


def allowed_uri(uri: str, policy: str) -> bool:
    if not uri.isascii() or not uri or len(uri) > URI_LIMIT or "\\" in uri:
        return False
    if any(ord(char) <= 32 or ord(char) == 127 for char in uri):
        return False
    try:
        parsed = urlsplit(uri)
        rule = POLICIES.get(policy)
        if rule is None or parsed.scheme not in rule.schemes or parsed.username is not None:
            return False
        if rule.web_host is not None:
            return parsed.port in (None, 443) and rule.web_host.fullmatch(parsed.hostname or "") is not None
        prefix = uri[:len(parsed.scheme) + 3]
        if not rule.case_sensitive_prefix:
            prefix = prefix.lower()
        return prefix == f"{parsed.scheme}://" and bool(parsed.netloc)
    except ValueError:
        return False


def select_target(uri: str, routes: tuple[LinkRoute, ...], runtime: Path, backend: str, profile: str) -> str | None:
    candidates: list[str] = []
    for route in routes:
        if allowed_uri(uri, route.policy) and route.target not in candidates:
            candidates.append(route.target)
    if not candidates:
        return None
    if len(candidates) > 1:
        running = {
            app.app_id
            for app in active_apps(runtime / "nslaunch")
            if app.profile == profile and app.backend == backend and app.app_id is not None
        }
        for candidate in candidates:
            if candidate in running:
                return candidate
    return candidates[0]


def read_request(connection: socket.socket, uid: int, routes: tuple[LinkRoute, ...],
                 runtime: Path, backend: str, profile: str) -> tuple[str, str]:
    credentials = struct.Struct("3i")
    _, peer_uid, _ = credentials.unpack(connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size))
    if peer_uid != uid:
        raise ValueError("different user")
    with connection.makefile("rb") as stream:
        line = stream.readline(URI_LIMIT + 2)
    if not line.endswith(b"\n"):
        raise ValueError("invalid request")
    uri = line[:-1].decode("ascii")
    target = select_target(uri, routes, runtime, backend, profile)
    if target is None:
        parsed = urlsplit(uri)
        raise ValueError(f"invalid link scheme={parsed.scheme!r} host={parsed.hostname!r}")
    return uri, target


def run_launcher(runtime: Path, launcher: str, backend: str, profile: str,
                 routes: tuple[LinkRoute, ...], portal_urls: bool, command: list[str]) -> int:
    info = runtime.stat(follow_symlinks=False)
    uid = os.getuid()
    if uid == 0 or not runtime.is_absolute() or not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
        raise ValueError("Sign-in links require the desktop user's private runtime directory")
    if not launcher or not Path(launcher).is_absolute() or not command:
        raise ValueError("Sign-in links require an absolute launcher and an app command")
    with tempfile.TemporaryDirectory(prefix=DIRECTORY_PREFIX, dir=runtime) as temporary, \
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        address = str(Path(temporary) / SOCKET_NAME)
        listener.bind(address)
        os.chmod(address, 0o600)
        listener.listen(PENDING_LIMIT)
        listener.settimeout(POLL_INTERVAL)
        child = subprocess.Popen(command, env={**os.environ, HOST_SOCKET: address})
        pending = []
        launch_command = [launcher, *(["--portal-urls"] if portal_urls else []), backend, profile]
        try:
            while child.poll() is None:
                pending = [process for process in pending if process.poll() is None]
                try:
                    connection, _ = listener.accept()
                except TimeoutError:
                    continue
                with connection:
                    connection.settimeout(IO_TIMEOUT)
                    try:
                        uri, target = read_request(connection, uid, routes, runtime, backend, profile)
                        if len(pending) >= PENDING_LIMIT:
                            raise ValueError("too many pending launches")
                        pending.append(subprocess.Popen([*launch_command, target],
                                                        env={**os.environ, LINK_URI: uri},
                                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                        stderr=subprocess.DEVNULL))
                    except (OSError, ValueError) as error:
                        reply = b"denied\n"
                        print(f"nslaunch: denied sandbox link ({error})", file=sys.stderr)
                    else:
                        reply = b"ok\n"
                    try:
                        connection.sendall(reply)
                    except OSError:
                        continue
        finally:
            if child.poll() is None:
                child.terminate()
                child.wait()
        return child.returncode if child.returncode >= 0 else 128 - child.returncode


def send_link_request(address: Path, uri: str) -> None:
    if not uri.isascii() or len(uri) > URI_LIMIT or any(ord(char) <= 32 or ord(char) == 127 for char in uri):
        raise ValueError("invalid link")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(IO_TIMEOUT + POLL_INTERVAL)
        connection.connect(str(address))
        connection.sendall(uri.encode("ascii") + b"\n")
        with connection.makefile("rb") as stream:
            if stream.readline(8) != b"ok\n":
                raise ValueError("link not accepted")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    host = commands.add_parser("run")
    host.add_argument("--portal-urls", action="store_true")
    host.add_argument("launcher")
    host.add_argument("backend", choices=BACKENDS)
    host.add_argument("profile")
    host.add_argument("routes")
    host.add_argument("command", nargs="+")
    commands.add_parser("open").add_argument("uri")
    commands.add_parser("exec").add_argument("command", nargs="+")
    args = parser.parse_args()
    try:
        if args.operation == "open":
            send_link_request(Path(os.environ["XDG_RUNTIME_DIR"]) / SOCKET_NAME, args.uri)
            return 0
        if args.operation == "exec":
            uri = os.environ.pop(LINK_URI)
            os.execv(args.command[0], [*args.command, uri])
        routes = parse_routes(args.routes)
        return run_launcher(Path(os.environ["XDG_RUNTIME_DIR"]),
                            args.launcher, args.backend, args.profile, routes, args.portal_urls, args.command)
    except (OSError, KeyError, ValueError):
        print("nslaunch: could not route sign-in link within this sandbox", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
