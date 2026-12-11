"""One bounded request to an owner-scoped WireGuard control socket."""

import argparse
import json
import pwd
import socket
import struct
from pathlib import Path


REQUEST_LIMIT = 1024
REPLY_LIMIT = 1024 * 1024
REQUEST_TIMEOUT = 4
REPLY_TIMEOUT = 75
# The bounded batch search can run several probes and live verifications per request.
SEARCH_REPLY_TIMEOUT = 25 * 60
COMMAND_ARGS = {"status": (), "countries": (), "exits": ("country",),
                "select-exit": ("country", "hostname"), "select-working-exit": ("country",)}


def read_message(connection, limit):
    with connection.makefile("rb") as stream:
        line = stream.readline(limit + 1)
    if not line.endswith(b"\n") or len(line) > limit:
        raise ValueError("Invalid sandbox WireGuard message length")
    message = json.loads(line)
    if not isinstance(message, dict):
        raise ValueError("Invalid sandbox WireGuard message")
    return message


def send_message(connection, message):
    connection.sendall(json.dumps(message, ensure_ascii=True).encode() + b"\n")


def arguments(message):
    operation = message.get("operation")
    if not isinstance(operation, str) or operation not in COMMAND_ARGS:
        raise ValueError("Unsupported sandbox WireGuard request")
    fields = COMMAND_ARGS[operation]
    if set(message) != {"operation", *fields} or any(not isinstance(message[field], str) for field in fields):
        raise ValueError("Invalid sandbox WireGuard arguments")
    return (operation, *(message[field] for field in fields))


def serve(user, dispatch):
    with socket.fromfd(0, socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(REQUEST_TIMEOUT)
        credentials = struct.Struct("3i")
        _, peer, _ = credentials.unpack(connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size))
        if peer != pwd.getpwnam(user).pw_uid:
            send_message(connection, {"error": "This sandbox belongs to a different user"})
            return
        try:
            result = dispatch(*arguments(read_message(connection, REQUEST_LIMIT)))
        except (ValueError, TimeoutError) as error:
            result = {"error": str(error)}
        except (OSError, KeyError, TypeError, SystemExit):
            result = {"error": "WireGuard controls or NordVPN catalogue are unavailable"}
        send_message(connection, result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("socket", type=Path)
    parser.add_argument("operation", choices=COMMAND_ARGS)
    parser.add_argument("arguments", nargs="*")
    args = parser.parse_args()
    fields = COMMAND_ARGS[args.operation]
    if len(args.arguments) != len(fields):
        parser.error("Wrong number of arguments for WireGuard desktop operation")
    message = {"operation": args.operation, **dict(zip(fields, args.arguments))}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(REPLY_TIMEOUT)
            connection.connect(str(args.socket))
            send_message(connection, message)
            if args.operation == "select-working-exit":
                connection.settimeout(SEARCH_REPLY_TIMEOUT)
            reply = read_message(connection, REPLY_LIMIT)
    except (OSError, ValueError):
        reply = {"error": "Sandbox WireGuard controls are unavailable or timed out"}
    print(json.dumps(reply))
    return int("error" in reply)


if __name__ == "__main__":
    raise SystemExit(main())
