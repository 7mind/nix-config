#!/usr/bin/env python3
import argparse
import fcntl
import ipaddress
import json
from pathlib import Path
import pwd
import socket
import struct
import subprocess
import sys


REQUEST_LIMIT = 4096
REPLY_LIMIT = 1024 * 1024
IO_TIMEOUT = 4
COMMAND_TIMEOUT = 8
REPLY_TIMEOUT = 4 * COMMAND_TIMEOUT + IO_TIMEOUT
OPERATIONS = ("status", "connect", "reconnect", "disconnect", "select-exit")


class ControlError(Exception):
    pass


class Tailscale:
    def __init__(self, executable: str, daemon_socket: str):
        self.command = [executable, f"--socket={daemon_socket}"]

    def run(self, *args: str) -> str:
        try:
            return subprocess.run([*self.command, *args], check=True, timeout=COMMAND_TIMEOUT,
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True).stdout
        except subprocess.CalledProcessError as error:
            detail = (error.stderr or error.stdout or "").strip()
            if detail:
                print(f"tailscale {' '.join(args)} failed (rc={error.returncode}): {detail}", file=sys.stderr)
            raise ControlError("The sandbox Tailscale operation failed or timed out") from error
        except (OSError, subprocess.SubprocessError) as error:
            print(f"tailscale {' '.join(args)} failed: {error}", file=sys.stderr)
            raise ControlError("The sandbox Tailscale operation failed or timed out") from error

    def status(self) -> dict:
        return json.loads(self.run("status", "--json"))


def offered_exits(status: dict) -> list[dict]:
    exits = []
    for peer in (status.get("Peer") or {}).values():
        if peer.get("ExitNodeOption") is not True or not peer["ID"]:
            continue
        addresses = peer.get("TailscaleIPs") or []
        if not addresses:
            continue
        address = str(ipaddress.ip_address(addresses[0]))
        dns = peer.get("DNSName", "").rstrip(".")
        exits.append({"id": peer["ID"], "label": dns or peer["HostName"], "address": address,
                      "online": peer.get("Online") is True})
    return sorted(exits, key=lambda peer: (peer["label"].casefold(), peer["id"]))


def view(status: dict, default_exit: str) -> dict:
    selected = status.get("ExitNodeStatus")
    observed = None if selected is None else {"id": selected["ID"], "online": selected["Online"]}
    return {"state": status["BackendState"], "exit": observed,
            "choices": offered_exits(status), "defaultExit": default_exit}


def operation(request: dict, client: Tailscale, default_exit: str, lock_path: Path) -> dict:
    op = request.get("operation")
    if op == "status" and set(request) == {"operation"}:
        return view(client.status(), default_exit)
    if op in ("connect", "reconnect", "disconnect") and set(request) == {"operation"}:
        target = None
    elif op == "select-exit" and set(request) == {"operation", "id"} and isinstance(request["id"], str):
        target = request["id"]
    else:
        raise ControlError("Unsupported sandbox VPN request")

    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ControlError("A Tailscale operation is already in progress") from error
        status = client.status()
        state = status["BackendState"]
        if op == "connect":
            if state == "Stopped":
                client.run("up")
            elif state != "Running":
                raise ControlError("Tailscale is not ready to connect; check enrollment")
        elif op == "reconnect":
            if state != "Running":
                raise ControlError("Tailscale is not connected")
            client.run("down")
            client.run("up")
        elif op == "disconnect" and state != "Stopped":
            if state not in ("Running", "Starting"):
                raise ControlError("Tailscale is not connected")
            client.run("down")
        elif op == "select-exit":
            if state != "Running":
                raise ControlError("Connect Tailscale before selecting an exit")
            match = next((peer for peer in offered_exits(status) if peer["id"] == target and peer["online"]), None)
            if match is None:
                raise ControlError("The selected exit is no longer available")
            client.run("set", f"--exit-node={match['address']}")
        return view(client.status(), default_exit)


def read_message(connection: socket.socket, limit: int) -> dict:
    with connection.makefile("rb") as stream:
        line = stream.readline(limit + 1)
    if not line.endswith(b"\n") or len(line) > limit:
        raise ControlError("Invalid sandbox VPN message length")
    message = json.loads(line)
    if not isinstance(message, dict):
        raise ControlError("Invalid sandbox VPN message")
    return message


def send_message(connection: socket.socket, message: dict) -> None:
    connection.sendall(json.dumps(message, ensure_ascii=True).encode() + b"\n")


def serve(client: Tailscale, user: str, default_exit: str, lock_path: Path) -> None:
    with socket.fromfd(0, socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(IO_TIMEOUT)
        _, peer, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        try:
            if peer != pwd.getpwnam(user).pw_uid:
                raise ControlError("This sandbox belongs to a different user")
            request = read_message(connection, REQUEST_LIMIT)
            send_message(connection, {"status": operation(request, client, default_exit, lock_path)})
        except ControlError as error:
            send_message(connection, {"error": str(error)})
        except (OSError, UnicodeError, KeyError, TypeError, ValueError):
            send_message(connection, {"error": "Sandbox VPN status or request is unavailable"})


def exchange(socket_path: str, request: dict) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(REPLY_TIMEOUT)
        connection.connect(socket_path)
        send_message(connection, request)
        return read_message(connection, REPLY_LIMIT)


def main() -> int:
    parser = argparse.ArgumentParser(description="Restricted desktop interface to one nslaunch Tailscale client")
    commands = parser.add_subparsers(dest="mode", required=True)
    server = commands.add_parser("serve")
    server.add_argument("tailscale")
    server.add_argument("daemon_socket")
    server.add_argument("user")
    server.add_argument("default_exit")
    server.add_argument("lock_path", type=Path)
    request = commands.add_parser("request")
    request.add_argument("socket")
    request.add_argument("operation", choices=OPERATIONS)
    request.add_argument("id", nargs="?")
    args = parser.parse_args()
    if args.mode == "serve":
        serve(Tailscale(args.tailscale, args.daemon_socket), args.user, args.default_exit, args.lock_path)
        return 0
    message = {"operation": args.operation}
    if args.id is not None:
        message["id"] = args.id
    try:
        reply = exchange(args.socket, message)
    except (OSError, ControlError, ValueError):
        reply = {"error": "Sandbox VPN controls are unavailable"}
    print(json.dumps(reply))
    return 0 if "status" in reply else 1


if __name__ == "__main__":
    sys.exit(main())
