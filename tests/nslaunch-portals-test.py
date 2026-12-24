#!/usr/bin/env python3
import os
from contextlib import ExitStack
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from uuid import uuid4

from gi.repository import Gio, GLib


SOURCES = Path(__file__).resolve().parents[1] / "pkg/nslaunch"
sys.path.insert(0, str(SOURCES))
import desktop_portal as portal

DAEMON = Path(shutil.which("dbus-daemon"))
PROXY = Path(shutil.which("xdg-dbus-proxy"))
PYTHON = Path(sys.executable)


class SelectedFiles:
    def __init__(self, directory):
        self.directory = directory
        self.opens = []

    def begin(self, options, finish):
        self.opens.append(options)
        if options["handle_token"].get_string() == "abandon":
            (self.directory / "opened").touch()
            return lambda: (self.directory / "cancelled").touch()
        source = GLib.idle_add(lambda: (finish(0, ["file:///fixture/selected file"]), GLib.SOURCE_REMOVE)[1])
        return lambda: GLib.source_remove(source)

    def close(self):
        pass


CLIENT = """
import sys, time
from pathlib import Path
from gi.repository import Gio, GLib
sys.path.insert(0, sys.argv[1])
import desktop_portal as p
fixture = Path(sys.argv[3])
urls, files = (value == 'True' for value in sys.argv[4:])
address = sys.argv[2]
bus = p.connect(address)

def call(interface, member, parameters):
    return bus.call_sync(p.DESKTOP, p.DESKTOP_PATH, interface, member, parameters, None,
                         Gio.DBusCallFlags.NONE, 1500, None)

def absent(interface, member, parameters):
    try:
        call(interface, member, parameters)
    except GLib.Error as err:
        assert Gio.DBusError.get_remote_error(err) in ('org.freedesktop.DBus.Error.AccessDenied',
                                                      'org.freedesktop.DBus.Error.UnknownMethod'), str(err)
    else:
        raise AssertionError(f'{interface}.{member} unexpectedly available')

if urls:
    assert p.open_uri_via_portal(address, 'https://app.slack.com/signin') == 0
    assert p.open_uri_via_portal(address, 'https://example.net/') == 1
else:
    absent(p.OPEN_URI, 'OpenURI', GLib.Variant('(ssa{sv})', ('', 'https://app.slack.com/signin', {})))

chooser = GLib.Variant('(ssa{sv})', ('', 'Untrusted title', {'handle_token': GLib.Variant('s', 'file_request')}))
if files:
    handle = p.request_path(bus.get_unique_name(), 'file_request')
    result = []
    loop = GLib.MainLoop()
    def response(_bus, _sender, _path, _interface, _member, parameters):
        result.append(parameters.unpack())
        loop.quit()
    bus.signal_subscribe(p.DESKTOP, p.REQUEST, 'Response', handle, None, Gio.DBusSignalFlags.NONE, response)
    assert call(p.FILE_CHOOSER, 'OpenFile', chooser).unpack() == (handle,)
    GLib.timeout_add_seconds(2, lambda: (loop.quit(), GLib.SOURCE_REMOVE)[1])
    loop.run()
    assert result == [(0, {'uris': ['file:///fixture/selected file']})], result
    absent(p.FILE_CHOOSER, 'SaveFile', chooser)
else:
    absent(p.FILE_CHOOSER, 'OpenFile', chooser)

try:
    bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus', 'RequestName',
                  GLib.Variant('(su)', ('org.example.GuestService', 0)), None, Gio.DBusCallFlags.NONE, 1500, None)
except GLib.Error as err:
    assert Gio.DBusError.get_remote_error(err) in ('org.freedesktop.DBus.Error.AccessDenied',
                                                  'org.freedesktop.DBus.Error.ServiceUnknown'), str(err)
else:
    raise AssertionError('guest can own names on private portal bus')

if files:
    def await_marker(name):
        deadline = time.monotonic() + 2
        while not (fixture / name).exists():
            assert time.monotonic() < deadline, f'missing {name} after file request'
            time.sleep(.01)
    call(p.FILE_CHOOSER, 'OpenFile', GLib.Variant('(ssa{sv})', ('', '', {'handle_token': GLib.Variant('s', 'abandon')})))
    await_marker('opened')
    bus.close_sync(None)
    await_marker('cancelled')
"""


class PortalTest(unittest.TestCase):
    def test_only_the_enabled_interfaces_are_routed_on_the_private_bus(self):
        for urls, files in ((True, False), (False, True), (True, True)):
            with self.subTest(urls=urls, files=files), tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
                root = Path(temporary)
                address, _ = portal.private_bus(DAEMON, root, stack)
                bus = portal.connect(address)
                stack.callback(bus.close_sync, None)
                opened = []

                def open_link(uri):
                    if uri != "https://app.slack.com/signin":
                        raise ValueError("unapproved link")
                    opened.append(uri)

                file_picker = SelectedFiles(root)
                service = portal.Portal(bus, open_link if urls else None, file_picker if files else None)
                stack.callback(service.close)
                socket = root / "proxy"
                portal.filtered_socket(PROXY, address, socket, urls, files, stack)
                with subprocess.Popen([PYTHON, "-B", "-c", CLIENT, str(SOURCES), f"unix:path={socket}",
                                       str(root), str(urls), str(files)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      text=True) as child:
                    stack.callback(portal.stop, child)
                    loop = GLib.MainLoop()

                    def finished():
                        if child.poll() is not None:
                            loop.quit()
                            return GLib.SOURCE_REMOVE
                        return GLib.SOURCE_CONTINUE

                    poll = GLib.timeout_add(25, finished)
                    timeout = GLib.timeout_add_seconds(10, lambda: (child.kill(), GLib.SOURCE_REMOVE)[1])
                    loop.run()
                    if GLib.MainContext.default().find_source_by_id(poll) is not None:
                        GLib.source_remove(poll)
                    if GLib.MainContext.default().find_source_by_id(timeout) is not None:
                        GLib.source_remove(timeout)
                    out, err = child.communicate()
                    self.assertEqual(child.returncode, 0, out + err)
                self.assertEqual(opened, ["https://app.slack.com/signin"] if urls else [])
                self.assertEqual(len(file_picker.opens), 2 if files else 0)

    def test_url_portal_and_legacy_transport_keep_the_broker_profile(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = root / "launch"
            launcher.write_text(f"#!{shutil.which('bash')}\n"
                                "printf '%s|%s\\n' \"$*\" \"$NSLAUNCH_LINK_URI\" >> \"$RECEIPT\"\n")
            launcher.chmod(0o700)
            approved = "https://app.slack.com/signin"
            for backend, profile, experimental in (("ts", "legacy", False), ("wg", "canary", True)):
                with self.subTest(profile=profile):
                    receipt = root / uuid4().hex
                    # The host broker supplies the private socket; no host session bus exists in this fixture.
                    cmd = [PYTHON, "-B", SOURCES / "desktop_links.py", "run",
                           *(["--portal-urls"] if experimental else []), launcher, backend, profile,
                           "slack-web:firefox", "--"]
                    if experimental:
                        cmd += [PYTHON, "-B", SOURCES / "desktop_portal.py", "run", "--daemon", DAEMON,
                                "--proxy", PROXY, "--urls", "--display-name", "Fixture", "--"]
                    code = """
import os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from desktop_links import HOST_SOCKET, send_link_request
if 'NSLAUNCH_PORTAL_SOCKET' in os.environ:
    from desktop_portal import open_uri_via_portal
    address = 'unix:path=' + os.environ['NSLAUNCH_PORTAL_SOCKET']
    assert open_uri_via_portal(address, 'https://example.net/') == 1
    assert open_uri_via_portal(address, sys.argv[2]) == 0
else:
    send_link_request(Path(os.environ[HOST_SOCKET]), sys.argv[2])
for attempt in range(100):
    if Path(os.environ['RECEIPT']).exists(): break
    time.sleep(.02)
else: raise AssertionError('router did not launch the browser')
"""
                    env = dict(os.environ, XDG_RUNTIME_DIR=str(root), RECEIPT=str(receipt))
                    env.pop("DBUS_SESSION_BUS_ADDRESS", None)
                    env.pop("NSLAUNCH_PORTAL_SOCKET", None)
                    result = subprocess.run([*cmd, PYTHON, "-B", "-c", code, SOURCES, approved],
                                            env=env, text=True, capture_output=True, timeout=15)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    flags = "--portal-urls " if experimental else ""
                    self.assertEqual(receipt.read_text().splitlines(), [f"{flags}{backend} {profile} firefox|{approved}"])


if __name__ == "__main__":
    unittest.main()
