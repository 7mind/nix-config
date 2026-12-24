"""Host-side OpenFile broker for a single launch's read-only Documents view."""

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import sys
import tempfile
from urllib.parse import unquote_to_bytes

from gi.repository import Gio, GLib


BUS = "org.freedesktop.DBus"
BUS_PATH = "/org/freedesktop/DBus"
DESKTOP = "org.freedesktop.portal.Desktop"
DESKTOP_PATH = "/org/freedesktop/portal/desktop"
CHOOSER = "org.freedesktop.portal.FileChooser"
REQUEST = "org.freedesktop.portal.Request"
DOCUMENTS = "org.freedesktop.portal.Documents"
DOCUMENTS_PATH = "/org/freedesktop/portal/documents"
APP_ID = re.compile(r"(?:[a-zA-Z0-9_]+\.)+[a-zA-Z0-9_-]+")
DOCUMENT_ID = re.compile(r"[a-zA-Z0-9_]{1,64}")
CALL_TIMEOUT_MS = 3000
CHOOSER_TIMEOUT_SECONDS = 180
MAX_PENDING = 4
MAX_FILES = 16
MAX_DOCUMENTS = 32
MAX_BYTES = 64 * 1024 * 1024
COPY_CHUNK = 128 * 1024
MAX_URI = 16384
NO_AUTO_START = Gio.DBusCallFlags.NO_AUTO_START


def diagnostic(reason: str) -> None:
    # D-Bus and OS exception messages may contain the original path.
    print(f"nslaunch: file portal: {reason}", file=sys.stderr)


def service_owner(connection: Gio.DBusConnection, name: str) -> str:
    def bus_call(method: str, args: GLib.Variant, result: str) -> GLib.Variant:
        return connection.call_sync(BUS, BUS_PATH, BUS, method, args, GLib.VariantType(result),
                                    NO_AUTO_START, CALL_TIMEOUT_MS, None)

    args = GLib.Variant("(s)", (name,))
    try:
        return bus_call("GetNameOwner", args, "(s)").unpack()[0]
    except GLib.Error as error:
        if Gio.DBusError.get_remote_error(error) != f"{BUS}.Error.NameHasNoOwner":
            raise
    bus_call("StartServiceByName", GLib.Variant("(su)", (name, 0)), "(u)")
    return bus_call("GetNameOwner", args, "(s)").unpack()[0]


def selected_path(uri: str) -> Path:
    if (len(uri) > MAX_URI or not uri.isascii() or not uri.startswith("file:///")
            or any(c in uri for c in "?#\\") or any(ord(c) <= 32 or ord(c) == 127 for c in uri)
            or re.search(r"%(?![0-9a-fA-F]{2})|%2[fF]", uri)):
        raise ValueError("chooser returned an invalid local file URI")
    path = unquote_to_bytes(uri[len("file://"):])
    if b"\0" in path or any(part in (b"", b".", b"..") for part in path[1:].split(b"/")):
        raise ValueError("chooser returned an invalid local file path")
    return Path(os.fsdecode(path))


def snapshot_file(fds: Gio.UnixFDList, path: Path, output: Path, limit: int) -> tuple[int, int]:
    # The chooser returns a pathname. Pin each directory without following
    # symlinks, then inspect the leaf before opening that exact inode for reading.
    probe_flags = os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC
    directory_flags = probe_flags | os.O_DIRECTORY
    parent = os.open("/", directory_flags)
    with ExitStack() as stack:
        try:
            for name in path.parts[1:-1]:
                child = os.open(name, directory_flags, dir_fd=parent)
                os.close(parent)
                parent = child
            probe = os.open(path.name, probe_flags, dir_fd=parent)
        finally:
            os.close(parent)
        stack.callback(os.close, probe)
        if not stat.S_ISREG(os.fstat(probe).st_mode):
            raise ValueError("chooser selection is not a regular file")
        proc_fd = f"/proc/self/fd/{probe}"
        if Path(os.readlink(proc_fd)) != path:
            raise ValueError("chooser selection changed")
        source = os.open(proc_fd, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK)
        stack.callback(os.close, source)
        if os.fstat(source).st_size > limit:
            raise ValueError("snapshot exceeds the remaining size limit")
        size = 0
        with output.open("xb") as copy:
            while block := os.read(source, min(COPY_CHUNK, limit - size + 1)):
                size += len(block)
                if size > limit:
                    raise ValueError("snapshot exceeds the remaining size limit")
                copy.write(block)
        output.chmod(0o400)
        fd = os.open(output, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        stack.callback(os.close, fd)
        return fds.append(fd), size


@dataclass
class OpenRequest:
    path: str
    multiple: bool
    finish: Callable[[int, list[str]], None]
    subscription: int = 0
    timer: GLib.Source | None = None
    acknowledged: bool = False
    response: GLib.Variant | None = None


class HostFiles:
    """Use on one GLib main context, with a fresh, launch-specific app ID.

    Only guest paths are returned over D-Bus. Documents receives snapshots in
    private staging so its pathname-based opens never follow the original path.
    """

    def __init__(self, connection: Gio.DBusConnection, runtime: Path, app_id: str,
                 guest_document_dir: Path, display_name: str, staging_root: Path):
        if not 0 < len(app_id) <= 255 or not APP_ID.fullmatch(app_id):
            raise ValueError("file portal requires a valid launch-specific Documents app ID")
        if (runtime.anchor != "/" or ".." in runtime.parts
                or guest_document_dir.anchor != "/" or ".." in guest_document_dir.parts
                or guest_document_dir == Path("/")):
            raise ValueError("file portal requires absolute, normalized runtime and guest document paths")
        sender = connection.get_unique_name()
        if not sender or not sender.startswith(":"):
            raise ValueError("file portal requires a host session bus connection")
        self._sender_path = sender[1:].replace(".", "_")
        self._connection = connection
        self._context = GLib.MainContext.ref_thread_default()
        self._app_id = app_id
        self._guest_dir = guest_document_dir
        self._display_name = display_name
        self._mount = runtime / "doc"
        try:
            self._documents = service_owner(connection, DOCUMENTS)
            mount = self._document_call("GetMountPoint", None, "(ay)").get_child_value(0)
        except GLib.Error:
            raise ValueError("file portal could not locate the host Documents mount") from None
        if not self._expected_mount(mount):
            raise ValueError("file portal received an unexpected host Documents mount")
        try:
            self._desktop = service_owner(connection, DESKTOP)
            chooser_version = connection.call_sync(
                self._desktop, DESKTOP_PATH, f"{BUS}.Properties", "Get", GLib.Variant("(ss)", (CHOOSER, "version")),
                GLib.VariantType("(v)"), NO_AUTO_START, CALL_TIMEOUT_MS, None,
            ).get_child_value(0).get_variant()
            if chooser_version.get_type_string() != "u" or chooser_version.get_uint32() < 1:
                raise ValueError("file portal received an invalid host FileChooser version")
        except GLib.Error:
            raise ValueError("file portal could not reach the host FileChooser service") from None
        self.document_view = self._mount / "by-app" / app_id
        self._pending: dict[str, OpenRequest] = {}
        self._opening: set[str] = set()
        self._grants: set[str] = set()
        self._closed = False
        self._uncertain_export = False
        self._staging = tempfile.TemporaryDirectory(prefix="selected-", dir=staging_root)
        self._copied_bytes = 0

    def _expected_mount(self, mount: GLib.Variant) -> bool:
        return bytes(mount.unpack()) == os.fsencode(self._mount) + b"\0"

    def _document_call(self, method: str, parameters: GLib.Variant | None, result: str) -> GLib.Variant:
        return self._connection.call_sync(self._documents, DOCUMENTS_PATH, DOCUMENTS, method, parameters,
                                          GLib.VariantType(result), NO_AUTO_START, CALL_TIMEOUT_MS, None)

    def begin(self, options: dict[str, GLib.Variant],
              finish: Callable[[int, list[str]], None]) -> Callable[[], None]:
        if (self._closed or self._uncertain_export or len(self._grants) >= MAX_DOCUMENTS
                or self._copied_bytes >= MAX_BYTES or len(self._pending.keys() | self._opening) >= MAX_PENDING):
            diagnostic("no capacity for another file selection")
            finish(2, [])
            return lambda: None

        multiple = options.get("multiple", GLib.Variant("b", False))
        directory = options.get("directory", GLib.Variant("b", False))
        if multiple.get_type_string() != "b" or directory.get_type_string() != "b" or directory.get_boolean():
            diagnostic("only opening individual files is supported")
            finish(2, [])
            return lambda: None

        token = f"nslaunch_{secrets.token_hex(16)}"
        path = f"{DESKTOP_PATH}/request/{self._sender_path}/{token}"
        req = OpenRequest(path, multiple.get_boolean(), finish)
        self._pending[path] = req
        self._opening.add(path)

        def response(_connection, sender, object_path, _interface, _member, parameters):
            if (self._pending.get(path) is req and sender == self._desktop
                    and object_path == path and req.response is None):
                req.response = parameters
                if req.acknowledged:
                    self._respond(req)

        def opened(connection, result):
            self._opening.discard(path)
            try:
                handle = connection.call_finish(result).unpack()[0]
            except GLib.Error:
                handle = None
            if handle != path:
                if self._pending.get(path) is req:
                    diagnostic("host OpenFile failed or returned an unexpected handle")
                    self._cancel(req)
                    req.finish(2, [])
                return
            req.acknowledged = True
            if self._pending.get(path) is not req:
                # Close may have been issued before the host exported Request.
                self._close_request(path)
            elif req.response is not None:
                self._respond(req)

        def expire(*_args):
            if self._pending.get(path) is req:
                diagnostic("host FileChooser did not respond")
                self._cancel(req)
                req.finish(2, [])
            return GLib.SOURCE_REMOVE

        req.subscription = self._connection.signal_subscribe(
            self._desktop, REQUEST, "Response", path, None, Gio.DBusSignalFlags.NONE, response)
        req.timer = GLib.timeout_source_new_seconds(CHOOSER_TIMEOUT_SECONDS)
        req.timer.set_callback(expire)
        req.timer.attach(self._context)
        # No guest-provided parent, title, labels, filters or starting paths.
        host_options = {"handle_token": GLib.Variant("s", token), "multiple": multiple}
        self._connection.call(self._desktop, DESKTOP_PATH, CHOOSER, "OpenFile",
                              GLib.Variant("(ssa{sv})", ("", self._display_name, host_options)),
                              GLib.VariantType("(o)"), NO_AUTO_START, CALL_TIMEOUT_MS, None, opened)
        return lambda: self._cancel(req)

    def _forget(self, req: OpenRequest) -> None:
        self._pending.pop(req.path)
        self._connection.signal_unsubscribe(req.subscription)
        req.timer.destroy()

    def _close_request(self, path: str) -> None:
        self._connection.call(self._desktop, path, REQUEST, "Close", None,
                              GLib.VariantType("()"), NO_AUTO_START, CALL_TIMEOUT_MS, None, None)

    def _cancel(self, req: OpenRequest) -> None:
        if self._pending.get(req.path) is req:
            self._forget(req)
            self._close_request(req.path)

    def _respond(self, req: OpenRequest) -> None:
        self._forget(req)
        response = req.response
        if response.get_type_string() != "(ua{sv})":
            diagnostic("host FileChooser returned an invalid response")
            self._close_request(req.path)
            req.finish(2, [])
            return
        status = response.get_child_value(0).get_uint32()
        if status != 0:
            req.finish(1 if status == 1 else 2, [])
            return
        uris = response.get_child_value(1).lookup_value("uris", GLib.VariantType("as"))
        limit = min(MAX_FILES if req.multiple else 1, MAX_DOCUMENTS - len(self._grants))
        if self._uncertain_export or uris is None or not 1 <= uris.n_children() <= limit:
            diagnostic("host FileChooser returned a missing or excessive selection")
            req.finish(2, [])
            return
        try:
            paths = [selected_path(uri) for uri in uris.unpack()]
            fds = Gio.UnixFDList.new()
            handles = []
            copied = 0
            batch = Path(tempfile.mkdtemp(dir=self._staging.name))
            with ExitStack() as cleanup:
                cleanup.callback(shutil.rmtree, batch)
                for index, path in enumerate(paths):
                    folder = batch / str(index)
                    folder.mkdir(mode=0o700)
                    handle, size = snapshot_file(fds, path, folder / path.name, MAX_BYTES - self._copied_bytes - copied)
                    handles.append(handle)
                    copied += size
                cleanup.pop_all()
            self._copied_bytes += copied
        except (ValueError, OSError, GLib.Error):
            diagnostic("could not snapshot the selected local regular files within the size limit")
            req.finish(2, [])
            return

        # Track the uncertain state until all returned IDs are recorded for
        # cleanup, including if shutdown interrupts the call or reply handling.
        self._uncertain_export = True
        try:
            # Flags=0: non-reused, transient entries, no directory export.
            reply, _reply_fds = self._connection.call_with_unix_fd_list_sync(
                self._documents, DOCUMENTS_PATH, DOCUMENTS, "AddFull",
                GLib.Variant("(ahusas)", (handles, 0, self._app_id, ["read"])),
                GLib.VariantType("(asa{sv})"), NO_AUTO_START, CALL_TIMEOUT_MS, fds, None)
        except GLib.Error as error:
            diagnostic("host Documents export failed")
            # An explicit portal error is atomic on the pinned version. A
            # transport failure may have lost a committed export's reply.
            self._uncertain_export = not (Gio.DBusError.get_remote_error(error) or "").startswith(
                "org.freedesktop.portal.Error.")
            req.finish(2, [])
            return

        ids = reply.get_child_value(0).unpack()
        new_ids = {doc_id for doc_id in ids if DOCUMENT_ID.fullmatch(doc_id)} - self._grants
        mount = reply.get_child_value(1).lookup_value("mountpoint", GLib.VariantType("ay"))
        if len(ids) != len(paths) or len(new_ids) != len(paths) or mount is None or not self._expected_mount(mount):
            diagnostic("host Documents returned an invalid export")
            self._grants.update(sorted(new_ids)[:len(paths)])
            self._revoke(new_ids & self._grants)
            req.finish(2, [])
            return
        self._grants.update(new_ids)
        self._uncertain_export = False
        req.finish(0, [(self._guest_dir / doc_id / path.name).as_uri() for doc_id, path in zip(ids, paths)])

    def _revoke(self, doc_ids: set[str]) -> None:
        if not doc_ids:
            return
        # Bound shutdown to one round of calls, not one timeout per document.
        # Do not dispatch FileChooser/guest callbacks while revoking grants.
        context = GLib.MainContext.new()
        pending = set(doc_ids)

        def deleted(connection, result, doc_id):
            pending.remove(doc_id)
            try:
                connection.call_finish(result)
            except GLib.Error as error:
                if Gio.DBusError.get_remote_error(error) != "org.freedesktop.portal.Error.NotFound":
                    diagnostic("could not revoke a transient document grant")
                    return
            self._grants.discard(doc_id)

        context.push_thread_default()
        try:
            for doc_id in sorted(doc_ids):
                self._connection.call(self._documents, DOCUMENTS_PATH, DOCUMENTS, "Delete",
                                      GLib.Variant("(s)", (doc_id,)), GLib.VariantType("()"),
                                      NO_AUTO_START, CALL_TIMEOUT_MS, None, deleted, doc_id)
            while pending:
                context.iteration(True)
        finally:
            context.pop_thread_default()

    def close(self) -> None:
        self._closed = True
        for req in list(self._pending.values()):
            self._cancel(req)
        if self._uncertain_export:
            # This ID must be unique to this launch. Reconcile a lost AddFull
            # reply without returning or logging the List values (host paths).
            try:
                docs = self._document_call("List", GLib.Variant("(s)", (self._app_id,)), "(a{say})")
                docs = docs.get_child_value(0)
                if docs.n_children() > MAX_DOCUMENTS:
                    diagnostic("could not reconcile transient document grants")
                else:
                    self._grants.update(doc_id for doc_id in docs.unpack() if DOCUMENT_ID.fullmatch(doc_id))
            except GLib.Error:
                diagnostic("could not reconcile transient document grants")
        try:
            self._revoke(self._grants.copy())
        finally:
            self._staging.cleanup()
