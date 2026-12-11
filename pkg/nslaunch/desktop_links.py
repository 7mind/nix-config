#!/usr/bin/env python3
"""Route Slack sign-in links between declared apps in one nslaunch profile."""

import argparse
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


SOCKET_NAME = "nslaunch-link.sock"
DIRECTORY_PREFIX = "nslaunch-link-"
HOST_SOCKET = "NSLAUNCH_LINK_SOCKET"
LINK_URI = "NSLAUNCH_LINK_URI"
SLACK_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)*slack\.com")
URI_LIMIT = 8192
IO_TIMEOUT = 2
POLL_INTERVAL = 0.2
PENDING_LIMIT = 4


def allowed_uri(uri: str, target: str) -> bool:
    if not uri.isascii() or not uri or len(uri) > URI_LIMIT or "\\" in uri:
        return False
    if any(ord(char) <= 32 or ord(char) == 127 for char in uri):
        return False
    try:
        parsed = urlsplit(uri)
        if target == "brave":
            return (parsed.scheme == "https" and parsed.username is None and parsed.port in (None, 443)
                    and SLACK_HOST.fullmatch(parsed.hostname or "") is not None)
        return target == "slack" and uri.startswith("slack://") and bool(parsed.netloc) and parsed.username is None
    except ValueError:
        return False


def read_uri(connection: socket.socket, uid: int, target: str) -> str:
    credentials = struct.Struct("3i")
    _, peer_uid, _ = credentials.unpack(connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size))
    if peer_uid != uid:
        raise ValueError("different user")
    with connection.makefile("rb") as stream:
        line = stream.readline(URI_LIMIT + 2)
    if not line.endswith(b"\n"):
        raise ValueError("invalid request")
    uri = line[:-1].decode("ascii")
    if not allowed_uri(uri, target):
        raise ValueError("invalid link")
    return uri


def run_launcher(runtime: Path, launch: list[str], command: list[str]) -> int:
    info = runtime.stat(follow_symlinks=False)
    uid = os.getuid()
    if uid == 0 or not runtime.is_absolute() or not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
        raise ValueError("Slack links require the desktop user's private runtime directory")
    if not launch or not Path(launch[0]).is_absolute() or not command:
        raise ValueError("Slack links require an absolute launcher and an app command")
    with tempfile.TemporaryDirectory(prefix=DIRECTORY_PREFIX, dir=runtime) as temporary, \
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        address = str(Path(temporary) / SOCKET_NAME)
        listener.bind(address)
        os.chmod(address, 0o600)
        listener.listen(PENDING_LIMIT)
        listener.settimeout(POLL_INTERVAL)
        child = subprocess.Popen(command, env={**os.environ, HOST_SOCKET: address})
        pending = []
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
                        uri = read_uri(connection, uid, launch[-1])
                        if len(pending) >= PENDING_LIMIT:
                            raise ValueError("too many pending launches")
                        pending.append(subprocess.Popen(launch, env={**os.environ, LINK_URI: uri},
                                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                        stderr=subprocess.DEVNULL))
                    except (OSError, ValueError):
                        reply = b"denied\n"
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


def request_open(uri: str) -> int:
    if not uri.isascii() or len(uri) > URI_LIMIT or any(ord(char) <= 32 or ord(char) == 127 for char in uri):
        raise ValueError("invalid link")
    address = Path(os.environ["XDG_RUNTIME_DIR"]) / SOCKET_NAME
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(IO_TIMEOUT + POLL_INTERVAL)
        connection.connect(str(address))
        connection.sendall(uri.encode("ascii") + b"\n")
        with connection.makefile("rb") as stream:
            if stream.readline(8) != b"ok\n":
                raise ValueError("link not accepted")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    host = commands.add_parser("run")
    host.add_argument("launcher")
    host.add_argument("backend", choices=("ts", "wg", "nb"))
    host.add_argument("profile")
    host.add_argument("target", choices=("brave", "slack"))
    host.add_argument("command", nargs="+")
    commands.add_parser("open").add_argument("uri")
    commands.add_parser("exec").add_argument("command", nargs="+")
    args = parser.parse_args()
    try:
        if args.operation == "open":
            return request_open(args.uri)
        if args.operation == "exec":
            uri = os.environ.pop(LINK_URI)
            os.execv(args.command[0], [*args.command, uri])
        return run_launcher(Path(os.environ["XDG_RUNTIME_DIR"]),
                            [args.launcher, args.backend, args.profile, args.target], args.command)
    except (OSError, KeyError, ValueError):
        print("nslaunch: could not route Slack sign-in within this sandbox", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
