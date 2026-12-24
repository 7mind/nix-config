#!/usr/bin/env python3
"""Exercise the host file adapter on a real private bus (no desktop/FUSE required)."""

from contextlib import redirect_stderr
import fcntl
import io
import os
from pathlib import Path
from queue import Queue
import subprocess
import sys
import tempfile
from threading import Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from gi.repository import Gio, GLib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pkg/nslaunch"))
import desktop_files as files


INTERFACES = Gio.DBusNodeInfo.new_for_xml(f"""
<node>
  <interface name='{files.CHOOSER}'>
    <property name='version' type='u' access='read'/>
    <method name='OpenFile'>
      <arg type='s' direction='in'/><arg type='s' direction='in'/><arg type='a{{sv}}' direction='in'/>
      <arg type='o' direction='out'/>
    </method>
  </interface>
  <interface name='{files.REQUEST}'>
    <method name='Close'/>
    <signal name='Response'><arg type='u'/><arg type='a{{sv}}'/></signal>
  </interface>
  <interface name='{files.DOCUMENTS}'>
    <method name='GetMountPoint'><arg type='ay' direction='out'/></method>
    <method name='AddFull'>
      <arg type='ah' direction='in'/><arg type='u' direction='in'/><arg type='s' direction='in'/>
      <arg type='as' direction='in'/><arg type='as' direction='out'/><arg type='a{{sv}}' direction='out'/>
    </method>
    <method name='Delete'><arg type='s' direction='in'/></method>
    <method name='List'><arg type='s' direction='in'/><arg type='a{{say}}' direction='out'/></method>
  </interface>
</node>
""")
APP_ID = "org.nslaunch.TestLaunch"
GUEST = Path("/run/user/1000/doc")


def connect(address):
    flags = Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
    return Gio.DBusConnection.new_for_address_sync(address, flags, None, None)


def own_name(connection, name):
    result = connection.call_sync(files.BUS, files.BUS_PATH, files.BUS, "RequestName",
                                  GLib.Variant("(su)", (name, 4)), GLib.VariantType("(u)"),
                                  Gio.DBusCallFlags.NONE, 2000, None)
    if result.unpack() != (1,):
        raise RuntimeError("could not register fixture bus service")


class HostPortal:
    """Protocol stand-in: record actual fd payloads, grants and Close calls."""

    def __init__(self, address, mount):
        self.address = address
        self.mount = mount
        self.ready = Queue()
        self.calls = Queue()
        self.additions = []
        self.deletions = []
        self.grants = {}
        self.closes = []
        self.uris = None
        self.status = 0
        self.delayed = False
        self.wrong_handle = False
        self.wrong_mount = False
        self.lose_export_reply = False
        self.context = GLib.MainContext.new()
        self.loop = GLib.MainLoop.new(self.context, False)
        self.thread = Thread(target=self.serve, daemon=True)
        self.thread.start()
        error = self.ready.get(timeout=3)
        if error is not None:
            raise error

    def serve(self):
        self.context.push_thread_default()
        try:
            self.desktop = connect(self.address)
            self.documents = connect(self.address)
            self.chooser_registration = self.desktop.register_object(
                files.DESKTOP_PATH, INTERFACES.lookup_interface(files.CHOOSER), self.chooser,
                lambda *_args: GLib.Variant("u", 4), None)
            self.documents.register_object(files.DOCUMENTS_PATH, INTERFACES.lookup_interface(files.DOCUMENTS),
                                           self.document, None, None)
            own_name(self.desktop, files.DESKTOP)
            own_name(self.documents, files.DOCUMENTS)
        except Exception as error:
            self.ready.put(error)
        else:
            self.ready.put(None)
            self.loop.run()
            self.desktop.close_sync(None)
            self.documents.close_sync(None)
        finally:
            self.context.pop_thread_default()

    def close(self):
        self.loop.quit()
        self.thread.join(timeout=3)

    def chooser(self, connection, sender, _path, _interface, _member, args, invocation):
        parent, title, opts = args.unpack()
        requester = sender[1:].replace(".", "_")
        request = f"{files.DESKTOP_PATH}/request/{requester}/{opts['handle_token']}"
        connection.register_object(request, INTERFACES.lookup_interface(files.REQUEST), self.request, None, None)
        if self.uris is not None:
            # Deliberately emit first, before returning the method's handle.
            self.respond(request, self.uris, self.status)
        if not self.delayed:
            handle = request + "_unexpected" if self.wrong_handle else request
            invocation.return_value(GLib.Variant("(o)", (handle,)))
        self.calls.put((parent, title, opts, request, invocation if self.delayed else None))

    def request(self, _connection, _sender, path, _interface, _member, _args, invocation):
        self.closes.append(path)
        invocation.return_value(GLib.Variant("()", ()))

    def respond(self, request, uris, status=0, *, connection=None, signature="as"):
        params = GLib.Variant("(ua{sv})", (status, {"uris": GLib.Variant(signature, uris)}))
        (connection or self.desktop).emit_signal(None, request, files.REQUEST, "Response", params)

    def document(self, _connection, _sender, _path, _interface, member, args, invocation):
        mount = GLib.Variant("ay", os.fsencode(self.mount) + b"\0")
        if member == "GetMountPoint":
            invocation.return_value(GLib.Variant("(ay)", (mount.unpack(),)))
        elif member == "AddFull":
            handles, flags, app, permissions = args.unpack()
            fd_list = invocation.get_message().get_unix_fd_list()
            selected = []
            ids = []
            for handle in handles:
                fd = fd_list.get(handle)
                with os.fdopen(fd, "rb") as stream:
                    mode = fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE
                    selected.append((mode, stream.read()))
                    # Stand-in for the actual FUSE store, never read by the adapter.
                    doc_id = f"TestDoc_{len(self.additions)}_{handle}"
                    path = os.fsencode(os.readlink(f"/proc/self/fd/{fd}")) + b"\0"
                    self.grants[doc_id] = (app, path)
                    ids.append(doc_id)
            self.additions.append((flags, app, permissions, selected))
            extra = {"mountpoint": GLib.Variant("ay", b"/wrong/mount\0") if self.wrong_mount else mount}
            if not self.lose_export_reply:
                invocation.return_value(GLib.Variant("(asa{sv})", (ids, extra)))
        elif member == "Delete":
            doc_id, = args.unpack()
            self.deletions.append(doc_id)
            self.grants.pop(doc_id, None)
            invocation.return_value(GLib.Variant("()", ()))
        elif member == "List":
            app, = args.unpack()
            grants = {doc_id: path for doc_id, (owner, path) in self.grants.items() if app == owner}
            invocation.return_value(GLib.Variant("(a{say})", (grants,)))


class HostFilesTest(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.runtime = self.root / "runtime"
        self.runtime.mkdir(mode=0o700)
        self.host_dir = self.root / "private host folder"
        self.host_dir.mkdir()
        self.selected = self.host_dir / "résumé #.txt"
        self.selected.write_text("user-selected contents")
        config = self.root / "bus.conf"
        config.write_text('''<busconfig>
          <type>session</type><auth>EXTERNAL</auth><listen>unix:tmpdir=/tmp</listen>
          <policy context="default">
            <allow own="org.freedesktop.portal.Desktop"/>
            <allow own="org.freedesktop.portal.Documents"/>
            <allow send_destination="*"/><allow receive_sender="*"/>
          </policy>
        </busconfig>''')
        self.daemon = subprocess.Popen(["dbus-daemon", f"--config-file={config}", "--nofork", "--print-address=1"],
                                       stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.stop_bus)
        address = self.daemon.stdout.readline().strip()
        self.assertTrue(address)
        self.host = HostPortal(address, self.runtime / "doc")
        self.addCleanup(self.host.close)
        self.context = GLib.MainContext.new()
        self.context.push_thread_default()
        self.addCleanup(self.context.pop_thread_default)
        self.connection = connect(address)
        self.addCleanup(self.connection.close_sync, None)
        self.results = []
        self.diagnostics = io.StringIO()
        stderr = redirect_stderr(self.diagnostics)
        stderr.__enter__()
        self.addCleanup(stderr.__exit__, None, None, None)

    def stop_bus(self):
        self.daemon.terminate()
        self.daemon.wait(timeout=3)
        self.daemon.stdout.close()

    def start(self):
        adapter = files.HostFiles(self.connection, self.runtime, APP_ID, GUEST, "Open files for Sample App", self.root)
        self.addCleanup(adapter.close)
        return adapter

    def begin(self, adapter, options=None):
        return adapter.begin(options or {}, lambda code, uris: self.results.append((code, uris)))

    def poll(self, condition, *, timeout=4):
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            while self.context.pending():
                self.context.iteration(False)
            if condition():
                return
            sleep(0.005)
        self.fail("timed out waiting for fixture event")

    def test_immediate_response_exports_only_user_selection_read_only(self):
        second = self.host_dir / "audio.wav"
        second.write_bytes(b"selected audio")
        (self.host_dir / "other.txt").write_text("not selected")
        self.host.uris = [self.selected.as_uri(), second.as_uri()]
        adapter = self.start()
        self.assertEqual(adapter.document_view, self.runtime / "doc/by-app" / APP_ID)
        self.begin(adapter, {"handle_token": GLib.Variant("s", "guest_token"), "multiple": GLib.Variant("b", True),
                             "current_folder": GLib.Variant("ay", b"/host/private\0"),
                             "accept_label": GLib.Variant("s", "Guest text"),
                             "filters": GLib.Variant("a(sa(us))", [("Guest label", [(0, "*")])]),
                             "writable": GLib.Variant("b", True)})
        parent, title, opts, _, _ = self.host.calls.get(timeout=2)
        self.assertEqual((parent, title), ("", "Open files for Sample App"))
        self.assertEqual(set(opts), {"handle_token", "multiple"})
        self.assertRegex(opts["handle_token"], r"^nslaunch_[0-9a-f]{32}$")
        self.assertTrue(opts["multiple"])
        self.poll(lambda: self.results)
        self.assertEqual(self.host.additions, [(0, APP_ID, ["read"],
            [(os.O_RDONLY, b"user-selected contents"), (os.O_RDONLY, b"selected audio")])])
        self.assertEqual(self.results, [(0, [(GUEST / "TestDoc_0_0" / self.selected.name).as_uri(),
                                            (GUEST / "TestDoc_0_1" / second.name).as_uri()])])
        self.assertNotIn(str(self.host_dir), repr(self.results))
        adapter.close()
        self.assertEqual(self.host.deletions, ["TestDoc_0_0", "TestDoc_0_1"])
        self.assertEqual(self.host.grants, {})
        self.assertTrue(self.selected.exists())

    def test_export_uses_selected_bytes_not_the_original_path(self):
        self.host.uris = [self.selected.as_uri()]
        adapter = self.start()
        self.begin(adapter)
        self.poll(lambda: self.results)
        self.assertEqual(self.results[0][0], 0)
        _, pathname = next(iter(self.host.grants.values()))
        backing = Path(os.fsdecode(pathname[:-1]))
        self.assertNotEqual(backing, self.selected)
        self.selected.write_text("subsequent edit")
        self.assertEqual(backing.read_text(), "user-selected contents")
        adapter.close()
        self.assertFalse(backing.exists())

    def test_snapshot_capacity_refuses_big_selection_but_allows_smaller_file(self):
        adapter = self.start()
        self.host.uris = [self.selected.as_uri()]
        with patch.object(files, "MAX_BYTES", 4):
            self.begin(adapter)
            self.poll(lambda: self.results)
            self.assertEqual(self.results, [(2, [])])
            self.assertFalse(self.host.additions)
            self.selected.write_bytes(b"abc")
            self.begin(adapter)
            self.poll(lambda: len(self.results) == 2)
            self.assertEqual(self.results[1][0], 0)

    def test_unexpected_mount_fails_without_exposing_host_path(self):
        self.host.mount = self.host_dir
        with self.assertRaisesRegex(ValueError, "unexpected host Documents mount") as error:
            self.start()
        self.assertNotIn(str(self.host_dir), str(error.exception))

    def test_a_desktop_service_without_file_chooser_refuses_startup(self):
        self.host.desktop.unregister_object(self.host.chooser_registration)
        with self.assertRaisesRegex(ValueError, "FileChooser service"):
            self.start()

    def test_unexpected_handle_rejects_even_valid_early_response(self):
        self.host.wrong_handle = True
        self.host.uris = [self.selected.as_uri()]
        self.begin(self.start())
        self.poll(lambda: self.results)
        request = self.host.calls.get(timeout=2)[3]
        self.poll(lambda: self.host.closes)
        self.assertEqual(self.host.closes, [request])
        self.assertEqual(self.results, [(2, [])])
        self.assertFalse(self.host.additions)

    def test_only_exact_path_and_owner_are_allowed_and_user_cancel_is_preserved(self):
        self.begin(self.start())
        request = self.host.calls.get(timeout=2)[3]
        uris = [self.selected.as_uri()]
        self.host.respond(request + "_other", uris)
        self.host.respond(request, uris, connection=self.host.documents)
        self.host.desktop.flush_sync(None)
        self.host.documents.flush_sync(None)
        self.host.respond(request, uris, 1)
        self.poll(lambda: self.results)
        self.assertEqual(self.results, [(1, [])])
        self.assertFalse(self.host.additions)

    def test_cancel_before_handle_ack_and_close_do_not_finish_or_export(self):
        self.host.delayed = True
        adapter = self.start()
        cancel = self.begin(adapter)
        first = self.host.calls.get(timeout=2)
        cancel()
        cancel()
        self.poll(lambda: self.host.closes == [first[3]])
        self.host.respond(first[3], [self.selected.as_uri()])
        first[4].return_value(GLib.Variant("(o)", (first[3],)))
        self.poll(lambda: self.host.closes == [first[3], first[3]])
        self.host.delayed = False
        self.begin(adapter)
        second = self.host.calls.get(timeout=2)
        self.assertNotEqual(first[2]["handle_token"], second[2]["handle_token"])
        adapter.close()
        self.poll(lambda: self.host.closes.count(second[3]) >= 1)
        self.assertEqual(self.results, [])
        self.assertFalse(self.host.additions)

    def test_directory_request_never_reaches_host_chooser(self):
        self.begin(self.start(), {"directory": GLib.Variant("b", True)})
        self.assertEqual(self.results, [(2, [])])
        self.assertTrue(self.host.calls.empty())
        self.assertFalse(self.host.additions)

    def test_invalid_or_nonregular_selection_rejects_entire_batch(self):
        link = self.host_dir / "link"
        link.symlink_to(self.selected)
        fifo = self.host_dir / "pipe"
        os.mkfifo(fifo)
        alias = self.root / "folder alias"
        alias.symlink_to(self.host_dir, target_is_directory=True)
        adapter = self.start()
        for uri in (link.as_uri(), fifo.as_uri(), self.host_dir.as_uri(), "https://example.test/a",
                    "file://remote.example/a", self.selected.as_uri() + "#fragment", "file:///x%00x",
                    "file:///x/%2e%2e/y", "file:///x%2fy", "file:///x%xx", (alias / self.selected.name).as_uri()):
            with self.subTest(uri=uri):
                self.results.clear()
                self.host.uris = [self.selected.as_uri(), uri]
                self.begin(adapter, {"multiple": GLib.Variant("b", True)})
                self.poll(lambda: self.results)
                self.assertEqual(self.results, [(2, [])])
                self.assertFalse(self.host.additions)
        self.assertNotIn(str(self.host_dir), self.diagnostics.getvalue())

    def test_documents_mismatched_mount_revokes_grant_and_returns_no_paths(self):
        self.host.uris = [self.selected.as_uri()]
        self.host.wrong_mount = True
        self.begin(self.start())
        self.poll(lambda: self.results)
        self.assertEqual(self.results, [(2, [])])
        self.assertEqual(self.host.deletions, ["TestDoc_0_0"])
        self.assertEqual(self.host.grants, {})
        self.assertNotIn(str(self.host_dir), self.diagnostics.getvalue())

    def test_lost_add_reply_is_reconciled_for_this_launch_id_on_close(self):
        self.host.uris = [self.selected.as_uri()]
        self.host.lose_export_reply = True
        self.host.grants["Foreign_doc"] = ("org.nslaunch.OtherApp", b"/unselected\0")
        adapter = self.start()
        with patch.object(files, "CALL_TIMEOUT_MS", 250):
            self.begin(adapter)
            self.poll(lambda: self.results)
        self.assertEqual(self.results, [(2, [])])
        adapter.close()
        self.assertEqual(self.host.deletions, ["TestDoc_0_0"])
        self.assertEqual(set(self.host.grants), {"Foreign_doc"})
        self.assertNotIn(str(self.host_dir), self.diagnostics.getvalue())

    def test_bounds_on_requests_and_documents(self):
        adapter = self.start()
        with patch.object(files, "MAX_PENDING", 1), patch.object(files, "MAX_DOCUMENTS", 1):
            self.begin(adapter)
            request = self.host.calls.get(timeout=2)[3]
            self.begin(adapter)
            self.assertEqual(self.results, [(2, [])])
            self.host.respond(request, [self.selected.as_uri(), self.selected.as_uri()])
            self.poll(lambda: len(self.results) == 2)
            self.assertEqual(self.results[-1], (2, []))
            self.assertFalse(self.host.additions)
            self.host.uris = [self.selected.as_uri()]
            self.begin(adapter)
            self.poll(lambda: len(self.results) == 3)
            self.assertEqual(self.results[-1][0], 0)
            self.begin(adapter)
            self.assertEqual(self.results[-1], (2, []))
            self.assertEqual(len(self.host.additions), 1)
            self.assertEqual(self.host.calls.qsize(), 1)


if __name__ == "__main__":
    unittest.main()
