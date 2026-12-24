#!/usr/bin/env python3
"""Serve the experimental portal interfaces on a private per-launch bus."""

import argparse
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
import os
from pathlib import Path
import re
import select
import signal
import stat
import subprocess
import sys
import tempfile
from typing import Protocol
from uuid import uuid4
from xml.sax.saxutils import escape

from gi.repository import Gio, GLib

from desktop_links import HOST_SOCKET, send_link_request
from desktop_portal_paths import (APP_ID_PREFIX, DIRECTORY_PREFIX, HOST_DOCUMENT_VIEW, HOST_PORTAL_SOCKET,
                                  SOCKET, guest_documents)


DESKTOP = "org.freedesktop.portal.Desktop"
DESKTOP_PATH = "/org/freedesktop/portal/desktop"
REQUEST = "org.freedesktop.portal.Request"
OPEN_URI = "org.freedesktop.portal.OpenURI"
FILE_CHOOSER = "org.freedesktop.portal.FileChooser"
PROPERTIES = "org.freedesktop.DBus.Properties"
PORTAL_TIMEOUT = 5
CHECK_CHILD_MS = 100
REQUEST_LIMIT = 4
PRIMARY_OWNER = 1
REQUEST_TOKEN = re.compile(r"[A-Za-z0-9_]{1,128}\Z", re.ASCII)


def desktop_interface(name: str, methods: str) -> Gio.DBusInterfaceInfo:
    return Gio.DBusNodeInfo.new_for_xml(f"""
        <node><interface name='{name}'>
          {methods}<property name='version' type='u' access='read'/>
        </interface></node>""").interfaces[0]


OPEN_URI_INTERFACE = desktop_interface(OPEN_URI, """
    <method name='OpenURI'>
      <arg type='s' direction='in'/><arg type='s' direction='in'/>
      <arg type='a{sv}' direction='in'/><arg type='o' direction='out'/>
    </method>""")
FILE_INTERFACE = desktop_interface(FILE_CHOOSER, """
    <method name='OpenFile'>
      <arg type='s' direction='in'/><arg type='s' direction='in'/>
      <arg type='a{sv}' direction='in'/><arg type='o' direction='out'/>
    </method>""")
REQUEST_INTERFACE = Gio.DBusNodeInfo.new_for_xml(f"""
    <node><interface name='{REQUEST}'>
      <method name='Close'/>
      <signal name='Response'><arg type='u'/><arg type='a{{sv}}'/></signal>
    </interface></node>""").interfaces[0]


class FileChooser(Protocol):
    @property
    def document_view(self) -> Path: ...

    def begin(self, options: dict[str, GLib.Variant],
              finish: Callable[[int, list[str]], None]) -> Callable[[], None]: ...

    def close(self) -> None: ...


def request_path(sender: str, token: str) -> str:
    return f"{DESKTOP_PATH}/request/{sender[1:].replace('.', '_')}/{token}"


def connect(address: str) -> Gio.DBusConnection:
    connection = Gio.DBusConnection.new_for_address_sync(
        address, Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
        None, None,
    )
    connection.set_exit_on_close(False)
    return connection


def stop(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=PORTAL_TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def private_bus(daemon: Path, directory: Path, stack: ExitStack) -> tuple[str, subprocess.Popen]:
    config = directory / "bus.conf"
    config.write_text(f"""<busconfig>
      <type>session</type><auth>EXTERNAL</auth>
      <listen>unix:path={escape(str(directory / 'bus'))}</listen>
      <policy context='default'>
        <allow send_destination='*'/><allow receive_sender='*'/><allow own='{DESKTOP}'/>
      </policy>
    </busconfig>""")
    process = subprocess.Popen([daemon, "--nofork", "--print-address=1", f"--config-file={config}"],
                               stdout=subprocess.PIPE, text=True)
    stack.callback(stop, process)
    with process.stdout as stdout:
        if not select.select([stdout], [], [], PORTAL_TIMEOUT)[0] or not (address := stdout.readline().strip()):
            raise ValueError("private portal bus did not start")
    return address, process


def filtered_socket(proxy: Path, address: str, socket: Path, urls: bool, files: bool,
                    stack: ExitStack) -> subprocess.Popen:
    rules = [f"--call={DESKTOP}=org.freedesktop.DBus.Introspectable.Introspect@{DESKTOP_PATH}",
             f"--call={DESKTOP}={PROPERTIES}.Get@{DESKTOP_PATH}",
             f"--call={DESKTOP}={PROPERTIES}.GetAll@{DESKTOP_PATH}",
             f"--call={DESKTOP}={REQUEST}.Close@{DESKTOP_PATH}/request/*",
             f"--broadcast={DESKTOP}={REQUEST}.Response@{DESKTOP_PATH}/request/*"]
    if urls:
        rules.append(f"--call={DESKTOP}={OPEN_URI}.OpenURI@{DESKTOP_PATH}")
    if files:
        rules.append(f"--call={DESKTOP}={FILE_CHOOSER}.OpenFile@{DESKTOP_PATH}")
    read_fd, write_fd = os.pipe()
    try:
        process = subprocess.Popen([proxy, f"--fd={write_fd}", address, str(socket), "--filter", *rules],
                                   pass_fds=(write_fd,))
        stack.callback(stop, process)
        os.close(write_fd)
        write_fd = -1
        if not select.select([read_fd], [], [], PORTAL_TIMEOUT)[0] or not os.read(read_fd, 1):
            raise ValueError("filtered portal socket did not start")
        socket.chmod(0o600)
        # xdg-dbus-proxy uses its write end to watch this read end for hangup.
        stack.callback(os.close, read_fd)
        read_fd = -1
        return process
    finally:
        for fd in (read_fd, write_fd):
            if fd >= 0:
                os.close(fd)


@dataclass(frozen=True)
class PendingRequest:
    sender: str
    cancel: Callable[[], None]


class Portal:
    def __init__(self, bus: Gio.DBusConnection, open_link: Callable[[str], None] | None,
                 files: FileChooser | None):
        self.bus = bus
        self.open_link = open_link
        self.files = files
        self.pending: dict[str, PendingRequest] = {}
        for interface, enabled in ((OPEN_URI_INTERFACE, open_link is not None), (FILE_INTERFACE, files is not None)):
            if enabled:
                bus.register_object(DESKTOP_PATH, interface, self.handle, self.get_property, None)
        (status,) = bus.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "RequestName",
            GLib.Variant("(su)", (DESKTOP, int(Gio.BusNameOwnerFlags.DO_NOT_QUEUE))), GLib.VariantType.new("(u)"),
            Gio.DBusCallFlags.NONE, PORTAL_TIMEOUT * 1000, None,
        ).unpack()
        if status != PRIMARY_OWNER:
            raise ValueError("cannot own the private portal service name")
        self.owner_watch = bus.signal_subscribe(
            "org.freedesktop.DBus", "org.freedesktop.DBus", "NameOwnerChanged", "/org/freedesktop/DBus",
            None, Gio.DBusSignalFlags.NONE, self.owner_changed,
        )

    def owner_changed(self, _bus, _sender, _path, _interface, _member, parameters) -> None:
        name, old, new = parameters.unpack()
        if name == old and old.startswith(":") and not new:
            for request in list(self.pending.values()):
                if request.sender == old:
                    request.cancel()

    def close(self) -> None:
        self.bus.signal_unsubscribe(self.owner_watch)
        for request in list(self.pending.values()):
            request.cancel()

    @staticmethod
    def get_property(_connection, _sender, _path, _interface, _property):
        return GLib.Variant("u", 1)

    def handle(self, _connection, sender, _path, interface, method, parameters, invocation):
        subject = parameters.get_child_value(1).get_string()
        variant = parameters.get_child_value(2)
        entries = (variant.get_child_value(i) for i in range(variant.n_children()))
        options = {entry.get_child_value(0).get_string(): entry.get_child_value(1).get_variant() for entry in entries}
        token_value = options.get("handle_token")
        token = uuid4().hex if token_value is None else (
            token_value.get_string() if token_value.get_type_string() == "s" else ""
        )
        if not REQUEST_TOKEN.fullmatch(token):
            invocation.return_dbus_error("org.freedesktop.portal.Error.InvalidArgument", "Invalid request token")
            return
        path = request_path(sender, token)
        if path in self.pending or len(self.pending) >= REQUEST_LIMIT:
            invocation.return_dbus_error("org.freedesktop.portal.Error.Failed", "Too many requests or duplicate token")
            return

        cancel: Callable[[], None] | None = None

        def cleanup() -> None:
            self.bus.unregister_object(registration)
            self.pending.pop(path, None)

        def cancel_request() -> None:
            cleanup()
            if cancel is not None:
                cancel()

        def close(_bus, caller, _path, _interface, _method, _parameters, request):
            if caller != sender:
                request.return_dbus_error("org.freedesktop.portal.Error.NotAllowed", "Not the request owner")
                return
            cancel_request()
            request.return_value(GLib.Variant("()", ()))

        def finish(status: int, uris: list[str]) -> None:
            if self.pending.get(path) is not pending:
                return
            result = {"uris": GLib.Variant("as", uris)} if status == 0 and interface == FILE_CHOOSER else {}
            self.bus.emit_signal(sender, path, REQUEST, "Response", GLib.Variant("(ua{sv})", (status, result)))
            cleanup()

        def run() -> bool:
            nonlocal cancel
            if self.pending.get(path) is not pending:
                return GLib.SOURCE_REMOVE
            try:
                if interface == OPEN_URI and method == "OpenURI" and self.open_link is not None:
                    self.open_link(subject)
                    finish(0, [])
                elif interface == FILE_CHOOSER and method == "OpenFile" and self.files is not None:
                    cancel = self.files.begin(options, finish)
                else:
                    finish(2, [])
            except (OSError, ValueError, GLib.Error):
                finish(2, [])
            return GLib.SOURCE_REMOVE

        registration = self.bus.register_object(path, REQUEST_INTERFACE, close, None, None)
        pending = PendingRequest(sender, cancel_request)
        self.pending[path] = pending
        invocation.return_value(GLib.Variant("(o)", (path,)))
        GLib.idle_add(run)


def run(daemon: Path, proxy: Path, urls: bool, files: bool, display_name: str, command: list[str]) -> int:
    runtime = Path(os.environ["XDG_RUNTIME_DIR"])
    info = runtime.stat(follow_symlinks=False)
    if not runtime.is_absolute() or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("portal requires a private desktop runtime directory")
    with tempfile.TemporaryDirectory(prefix=DIRECTORY_PREFIX, dir=runtime) as tmp, ExitStack() as stack:
        directory = Path(tmp)
        address, daemon_process = private_bus(daemon, directory, stack)
        bus = connect(address)
        stack.callback(bus.close_sync, None)
        file_chooser = None
        environment = dict(os.environ)
        if files:
            from desktop_files import HostFiles

            host_address = f"unix:path={Gio.dbus_address_escape_value(str(runtime / 'bus'))}"
            if not re.fullmatch(re.escape(host_address) + r"(?:,guid=[0-9a-f]{32})?", os.environ["DBUS_SESSION_BUS_ADDRESS"]):
                raise ValueError("file portal requires the desktop session bus at XDG_RUNTIME_DIR/bus")
            host = connect(host_address)
            stack.callback(host.close_sync, None)
            document_id = f"{APP_ID_PREFIX}{uuid4().hex}"
            file_chooser = HostFiles(host, runtime, document_id, guest_documents(os.getuid()), display_name, directory)
            stack.callback(file_chooser.close)
            environment[HOST_DOCUMENT_VIEW] = str(file_chooser.document_view)
        open_link = None
        if urls:
            link_socket = Path(os.environ[HOST_SOCKET])

            def open_link(uri: str) -> None:
                send_link_request(link_socket, uri)

        server = Portal(bus, open_link, file_chooser)
        stack.callback(server.close)
        proxy_path = directory / SOCKET
        proxy_process = filtered_socket(proxy, address, proxy_path, urls, files, stack)
        environment[HOST_PORTAL_SOCKET] = str(proxy_path)
        child = subprocess.Popen(command, env=environment)
        stack.callback(stop, child)
        loop = GLib.MainLoop()

        def check() -> bool:
            if child.poll() is not None or any(process.poll() is not None for process in (daemon_process, proxy_process)):
                loop.quit()
                return GLib.SOURCE_REMOVE
            return GLib.SOURCE_CONTINUE

        interrupted = None

        def interrupt(sig: int) -> bool:
            nonlocal interrupted
            interrupted = sig
            loop.quit()
            return GLib.SOURCE_REMOVE

        GLib.timeout_add(CHECK_CHILD_MS, check)
        for sig in (signal.SIGINT, signal.SIGTERM):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, interrupt, sig)
        loop.run()
        if interrupted is not None:
            return 128 + interrupted
        status = child.poll()
        if status is None:
            raise ValueError("portal stopped while application was still running")
        return status if status >= 0 else 128 - status


def open_uri_via_portal(address: str, uri: str) -> int:
    bus = connect(address)
    token = uuid4().hex
    handle = request_path(bus.get_unique_name(), token)
    loop = GLib.MainLoop()
    result = 1
    timed_out = False

    def reply(_bus, _sender, _path, _interface, _member, parameters):
        nonlocal result
        (status, _) = parameters.unpack()
        result = 0 if status == 0 else 1
        loop.quit()

    def timeout() -> bool:
        nonlocal timed_out
        timed_out = True
        loop.quit()
        return GLib.SOURCE_REMOVE

    try:
        bus.signal_subscribe(DESKTOP, REQUEST, "Response", handle, None, Gio.DBusSignalFlags.NONE, reply)
        (returned_handle,) = bus.call_sync(
            DESKTOP, DESKTOP_PATH, OPEN_URI, "OpenURI",
            GLib.Variant("(ssa{sv})", ("", uri, {"handle_token": GLib.Variant("s", token)})),
            GLib.VariantType.new("(o)"), Gio.DBusCallFlags.NONE, PORTAL_TIMEOUT * 1000, None,
        ).unpack()
        if handle != returned_handle:
            raise ValueError("unexpected OpenURI request handle")
        deadline = GLib.timeout_add_seconds(PORTAL_TIMEOUT, timeout)
        loop.run()
        if not timed_out:
            GLib.source_remove(deadline)
        return result
    finally:
        bus.close_sync(None)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    host = commands.add_parser("run")
    host.add_argument("--daemon", type=Path, required=True)
    host.add_argument("--proxy", type=Path, required=True)
    host.add_argument("--urls", action="store_true")
    host.add_argument("--files", action="store_true")
    host.add_argument("--display-name", required=True)
    host.add_argument("command", nargs="+")
    commands.add_parser("open").add_argument("uri")
    args = parser.parse_args()
    try:
        if args.operation == "open":
            return open_uri_via_portal(os.environ["DBUS_SESSION_BUS_ADDRESS"], args.uri)
        if not args.urls and not args.files:
            host.error("at least one portal experiment is required")
        return run(args.daemon, args.proxy, args.urls, args.files, args.display_name, args.command)
    except (OSError, ValueError, KeyError, GLib.Error) as error:
        print(f"nslaunch: portal unavailable: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
