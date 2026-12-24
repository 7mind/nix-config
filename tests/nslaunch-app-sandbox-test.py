#!/usr/bin/env python3
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


RUNNER = Path(__file__).resolve().parents[1] / "pkg/nslaunch/app-sandbox.py"
PYTHON = Path(sys.executable).resolve()
BWRAP = Path(shutil.which("bwrap")).resolve()
BIN_PATH = PYTHON.parent
NETNS = Path("/proc/self/ns/net").stat().st_ino
PIDNS = Path("/proc/self/ns/pid").stat().st_ino
IPCNS = Path("/proc/self/ns/ipc").stat().st_ino


class SandboxTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.tmp = self.root / "tmp"
        self.runtime = self.root / "runtime"
        for path in (self.home, self.tmp, self.runtime):
            path.mkdir(mode=0o700)
        self.env = dict(os.environ, XDG_RUNTIME_DIR=str(self.runtime), SSH_AUTH_SOCK="host-ssh-agent",
                        DBUS_SESSION_BUS_ADDRESS="host-session-bus", PULSE_SERVER="host-pulse", DISPLAY=":0", WAYLAND_DISPLAY="",
                        XDG_SESSION_TYPE="x11")

    def run_app(self, code, *args, home=None, netns=NETNS, pass_fds=(), sandbox_options=(), host_prefix=()):
        return subprocess.run([*host_prefix, PYTHON, RUNNER, "--bwrap", BWRAP, "--home", home or self.home,
                               "--tmp", self.tmp, "--netns-inode", str(netns), "--namespace-config", "/etc",
                               "--bin-path", BIN_PATH, *sandbox_options, "--", PYTHON, "-c", code, *map(str, args)],
                              capture_output=True, text=True, env=self.env, pass_fds=pass_fds, timeout=10)

    def test_guest_state_persists_without_inheriting_host_paths_environment_or_fds(self):
        secret = self.runtime / "private"
        secret.write_text("host-only")
        with secret.open() as leaked:
            result = self.run_app("""
import os, pwd, sys
from pathlib import Path
assert Path.home() == Path.cwd() == Path('/home/sandbox')
assert pwd.getpwuid(os.getuid()).pw_dir == str(Path.home())
assert Path(os.environ['XDG_RUNTIME_DIR']).stat().st_mode & 0o777 == 0o700
assert os.environ['XDG_CONFIG_HOME'] == '/home/sandbox/.config'
netns, pidns, ipcns, secret, host_home, host_fd = sys.argv[1:]
assert Path('/proc/self/ns/net').stat().st_ino == int(netns)
assert Path('/proc/self/ns/pid').stat().st_ino != int(pidns)
assert Path('/proc/self/ns/ipc').stat().st_ino != int(ipcns)
for path in (secret, host_home, '/run/dbus', '/tmp/host-only'):
    assert not Path(path).exists(), path
for key in ('SSH_AUTH_SOCK', 'DBUS_SESSION_BUS_ADDRESS', 'PULSE_SERVER', 'DISPLAY', 'XDG_SESSION_TYPE'):
    assert key not in os.environ, key
try:
    os.fstat(int(host_fd))
except OSError:
    pass
else:
    raise AssertionError('host file descriptor survived')
for fd in Path('/proc/self/fd').iterdir():
    try:
        target = os.readlink(fd)
    except FileNotFoundError:
        continue
    assert not target.endswith(('/active.lock', '/launch.lock')), target
Path('saved').write_text('profile data')
Path('/tmp/rendezvous').write_text('private temporary data')
""", NETNS, PIDNS, IPCNS, secret, self.home, leaked.fileno(), pass_fds=(leaked.fileno(),))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.home / "saved").read_text(), "profile data")
        self.assertEqual((self.tmp / "rendezvous").read_text(), "private temporary data")
        again = self.run_app("from pathlib import Path; print(Path('/tmp/rendezvous').read_text())")
        self.assertEqual((again.returncode, again.stdout), (0, "private temporary data\n"), again.stderr)

    def test_app_keeps_the_host_timezone_name_and_honors_tz_override(self):
        zone = "America/New_York"
        zoneinfo = next(path for path in (Path("/etc/zoneinfo"), Path("/usr/share/zoneinfo")) if path.is_dir())
        host = [BWRAP, "--dev-bind", "/", "/", "--tmpfs", "/etc", "--ro-bind", str(zoneinfo), "/etc/zoneinfo",
                "--symlink", f"../etc/zoneinfo/{zone}", "/etc/localtime"]
        for path in ("/etc/passwd", "/etc/nsswitch.conf", "/etc/resolv.conf", "/etc/os-release"):
            host += ["--ro-bind", path, path]
        host += ["--"]
        probe = """
from datetime import datetime
from pathlib import Path
print(Path('/etc/localtime').resolve().relative_to('/etc/zoneinfo'))
print(datetime.fromtimestamp(1782907200).astimezone().strftime('%z'))
"""
        self.env.pop("TZ", None)
        self.env.pop("TZDIR", None)
        default = self.run_app(probe, host_prefix=host)
        self.assertEqual((default.returncode, default.stdout.splitlines()), (0, [zone, "-0400"]), default.stderr)

        self.env["TZ"] = "Asia/Kathmandu"
        override = self.run_app(probe, host_prefix=host)
        self.assertEqual((override.returncode, override.stdout.splitlines()), (0, [zone, "+0545"]), override.stderr)

    def test_portal_mounts_only_the_selected_view_and_sets_the_private_bus(self):
        portal = self.runtime / "nslaunch-portal-fixture"
        portal.mkdir(mode=0o700)
        docs = self.runtime / "doc"
        own = docs / "by-app" / ("io.smind.Nslaunch.Portal.p" + "0" * 32)
        own.mkdir(parents=True)
        (own / "selected").write_text("selected fixture")
        (docs / "unselected").touch()
        self.env.update(NSLAUNCH_PORTAL_SOCKET=str(portal / "portal.sock"), NSLAUNCH_PORTAL_DOCUMENT_VIEW=str(own))
        probe = """
import os, socket, sys
from pathlib import Path
runtime = Path(os.environ['XDG_RUNTIME_DIR'])
address = os.environ['DBUS_SESSION_BUS_ADDRESS']
assert address == 'unix:path=' + str(runtime / 'portal.sock')
assert not (runtime / 'bus').exists()
assert not (runtime / 'doc/unselected').exists()
assert not (runtime / 'doc/by-app').exists()
if sys.argv[1] == 'files':
    selected = runtime / 'doc/selected'
    assert selected.read_text() == 'selected fixture'
    try:
        selected.write_text('mutated')
    except OSError:
        pass
    else:
        raise AssertionError('document was mounted writable')
else:
    assert not (runtime / 'doc').exists()
with socket.socket(socket.AF_UNIX) as connection:
    connection.connect(address.removeprefix('unix:path='))
    connection.sendall(sys.argv[1].encode())
"""
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(self.env["NSLAUNCH_PORTAL_SOCKET"])
            (portal / "portal.sock").chmod(0o600)
            listener.listen()
            listener.settimeout(1)
            alias = self.root / "runtime-alias"
            alias.mkdir()
            aliased_host = (BWRAP, "--dev-bind", "/", "/", "--bind", self.runtime, alias, "--")
            for source, host in ((self.runtime, ()), (alias, aliased_host)):
                overlap = self.run_app("print('started')", host_prefix=host,
                                       sandbox_options=("--portal-files", "--ro-mount", source, "/mnt/runtime"))
                self.assertEqual((overlap.returncode, overlap.stdout), (1, ""), overlap.stderr)
                self.assertIn("shared path overlaps", overlap.stderr)
            for mode, option in (("files", ("--portal-files",)), ("urls", ("--portal-url-routes", "slack-web:firefox"))):
                result = self.run_app(probe, mode, sandbox_options=option)
                self.assertEqual(result.returncode, 0, result.stderr)
                peer, _ = listener.accept()
                with peer:
                    self.assertEqual(peer.recv(16), mode.encode())
        self.assertEqual((own / "selected").read_text(), "selected fixture")

    def test_wayland_grant_only_exposes_named_socket(self):
        self.env["WAYLAND_DISPLAY"] = "wayland-test"
        with socket.socket(socket.AF_UNIX) as listener, socket.socket(socket.AF_UNIX) as private:
            listener.bind(str(self.runtime / "wayland-test"))
            listener.listen()
            listener.settimeout(1)
            private.bind(str(self.runtime / "bus"))
            result = self.run_app("""
import os, socket
from pathlib import Path
runtime = Path(os.environ['XDG_RUNTIME_DIR'])
assert os.environ['XDG_SESSION_TYPE'] == 'wayland'
assert not (runtime / 'bus').exists()
with socket.socket(socket.AF_UNIX) as client:
    client.connect(str(runtime / os.environ['WAYLAND_DISPLAY']))
    client.sendall(b'wayland socket only')
""")
            self.assertEqual(result.returncode, 0, result.stderr)
            peer, _ = listener.accept()
            with peer:
                self.assertEqual(peer.recv(100), b"wayland socket only")

    def test_audio_grant_only_exposes_the_pulse_socket(self):
        pulse = self.runtime / "pulse"
        pulse.mkdir()
        (pulse / "private").touch()
        with socket.socket(socket.AF_UNIX) as listener, socket.socket(socket.AF_UNIX) as bus:
            listener.bind(str(pulse / "native"))
            listener.listen()
            listener.settimeout(1)
            bus.bind(str(self.runtime / "bus"))
            result = self.run_app("""
import os, socket
from pathlib import Path
runtime = Path(os.environ['XDG_RUNTIME_DIR'])
pulse = runtime / 'pulse' / 'native'
assert os.environ['PULSE_SERVER'] == f'unix:{pulse}'
assert list(pulse.parent.iterdir()) == [pulse]
assert not (runtime / 'bus').exists()
assert 'DBUS_SESSION_BUS_ADDRESS' not in os.environ
assert not Path('/dev/snd').exists()
with socket.socket(socket.AF_UNIX) as client:
    client.connect(str(pulse))
    client.sendall(b'pulse socket only')
""", sandbox_options=("--audio",))
            self.assertEqual(result.returncode, 0, result.stderr)
            peer, _ = listener.accept()
            with peer:
                self.assertEqual(peer.recv(100), b"pulse socket only")

    def test_missing_audio_socket_does_not_prevent_launch(self):
        result = self.run_app("import os; assert 'PULSE_SERVER' not in os.environ", sandbox_options=("--audio",))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("audio is unavailable", result.stderr)

    def test_downloads_grant_preserves_isolated_files_and_only_shares_the_configured_directory(self):
        host_downloads = self.root / "Downloads"
        shared = host_downloads / "shared"
        shared.mkdir(parents=True)
        (shared / "shared-file").write_text("host download")
        (host_downloads / "private-file").write_text("outside the grant")
        (self.home / "Downloads").mkdir()
        (self.home / "Downloads" / "isolated-file").write_text("profile download")
        result = self.run_app("""
from pathlib import Path
folder = Path.home() / 'Downloads'
assert (folder / 'shared-file').read_text() == 'host download'
assert not (folder / 'private-file').exists()
assert not (folder / 'isolated-file').exists()
(folder / 'new-download').write_text('app download')
""", sandbox_options=("--downloads", shared))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((shared / "new-download").read_text(), "app download")
        self.assertEqual((self.home / "Downloads" / "isolated-file").read_text(), "profile download")
        self.assertFalse((self.home / "Downloads" / "new-download").exists())

    def test_downloads_refuses_symlink_source_or_target(self):
        shared = self.runtime / "shared"
        shared.mkdir()
        alias = self.runtime / "alias"
        alias.symlink_to(shared)
        source = self.run_app("print('started')", sandbox_options=("--downloads", alias))
        self.assertEqual((source.returncode, source.stdout), (1, ""), source.stderr)
        (self.home / "Downloads").symlink_to(self.home)
        target = self.run_app("print('started')", sandbox_options=("--downloads", shared))
        self.assertEqual((target.returncode, target.stdout), (1, ""), target.stderr)

    def test_optional_downloads_skips_missing_host_dir_but_still_refuses_symlinks(self):
        missing = self.root / "NoSuchDownloads"
        result = self.run_app("""
from pathlib import Path
assert not (Path.home() / 'Downloads').exists()
print('ok')
""", sandbox_options=("--downloads-try", missing))
        self.assertEqual((result.returncode, result.stdout), (0, "ok\n"), result.stderr)
        self.assertIn("Downloads is not shared", result.stderr)

        real_dir = self.root / "RealDownloads"
        real_dir.mkdir(mode=0o700)
        alias = self.root / "DownloadsLink"
        alias.symlink_to(real_dir)
        sym = self.run_app("print('started')", sandbox_options=("--downloads-try", alias))
        self.assertEqual((sym.returncode, sym.stdout), (1, ""), sym.stderr)

    def test_certificate_grant_is_read_only_without_exposing_its_directory(self):
        archive = self.runtime / "approved-ca.tgz"
        archive.write_bytes(b"public CA fixture")
        (self.runtime / "private").touch()
        result = self.run_app("""
from pathlib import Path
archive = Path('/run/nslaunch/brave-ca-archive')
assert archive.read_bytes() == b'public CA fixture'
assert list(archive.parent.iterdir()) == [archive]
try:
    archive.write_bytes(b'changed')
except OSError:
    pass
else:
    raise AssertionError('read-only archive was writable')
""", sandbox_options=("--certificate-archive", archive))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(archive.read_bytes(), b"public CA fixture")

    def test_profile_mounts_respect_mode_and_only_share_configured_paths(self):
        source = self.root / "read only"
        source.mkdir()
        (source / "visible").write_text("read-only fixture")
        writable = self.root / "write"
        writable.mkdir()
        marker = self.root / "single-file"
        marker.write_text("file fixture")
        private = self.root / "private"
        private.touch()
        result = self.run_app("""
import errno, sys
from pathlib import Path
visible = Path('/mnt/shared/ro/visible')
assert visible.read_text() == 'read-only fixture'
try:
    visible.write_text('unexpected change')
except OSError as error:
    assert error.errno == errno.EROFS, error
else:
    raise AssertionError('read-only grant was writable')
assert Path('/mnt/single file').read_text() == 'file fixture'
assert not Path(sys.argv[1]).exists()
Path('/mnt/shared/rw/created').write_text('read-write fixture')
""", private, sandbox_options=("--ro-mount", source, "/mnt/shared/ro", "--ro-mount", marker, "/mnt/single file",
                                  "--rw-mount", writable, "/mnt/shared/rw"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((writable / "created").read_text(), "read-write fixture")
        self.assertEqual((source / "visible").read_text(), "read-only fixture")

    def test_invalid_mounts_prevent_application_launch(self):
        directory = self.root / "share"
        directory.mkdir()
        alias = self.root / "alias"
        alias.symlink_to(directory)
        cases = (
            ("relative", "/mnt/share", "source must be absolute"),
            (directory, "/mnt/../etc", "target must be"),
            (directory, "/home/sandbox/ghost", "target must be"),
            (alias, "/mnt/share", "source must be a regular file or directory"),
        )
        for source, target, reason in cases:
            with self.subTest(source=source, target=target):
                result = self.run_app("print('started')", sandbox_options=("--ro-mount", source, target))
                self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
                self.assertIn(reason, result.stderr)
        result = self.run_app("print('started')", sandbox_options=("--ro-mount", directory, "/mnt/share",
                                                                 "--rw-mount", self.runtime, "/mnt/share/nested"))
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        self.assertIn("Overlapping", result.stderr)

    def test_refuses_wrong_namespace_before_running_the_app(self):
        result = self.run_app("print('started')", netns=0)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("did not enter the requested network namespace", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_refuses_symlink_home(self):
        alias = self.root / "alias"
        alias.symlink_to(self.home)
        result = self.run_app("print('started')", home=alias)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("must be a private directory", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_preserves_app_exit_code(self):
        result = self.run_app("raise SystemExit(43)")
        self.assertEqual(result.returncode, 43, result.stderr)

    def test_profile_machine_id_and_hosts_persist_and_stay_isolated(self):
        probe = """
import errno, re
from pathlib import Path
mid = Path('/etc/machine-id').read_text()
assert re.fullmatch(r'[0-9a-f]{32}\\n', mid), repr(mid)
assert Path('/var/lib/dbus/machine-id').read_text() == mid
assert 'localhost' in Path('/etc/hosts').read_text()
for target in ('/etc/machine-id', '/etc/hosts'):
    try:
        Path(target).write_text('tampered\\n')
    except OSError as error:
        assert error.errno in (errno.EROFS, errno.EACCES), error
    else:
        raise AssertionError(f'{target} was writable')
print(mid.strip())
"""
        first = self.run_app(probe)
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.run_app(probe)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(first.stdout, second.stdout)
        host_mid = Path("/etc/machine-id")
        if host_mid.is_file():
            self.assertNotEqual(first.stdout.strip(), host_mid.read_text().strip())

        other_root = self.root / "other-profile"
        other_home = other_root / "home"
        other_root.mkdir(mode=0o700)
        other_home.mkdir(mode=0o700)
        other = self.run_app(probe, home=other_home)
        self.assertEqual(other.returncode, 0, other.stderr)
        self.assertNotEqual(first.stdout, other.stdout)

        (other_root / "machine-id").unlink()
        (other_root / "machine-id").symlink_to("/etc/os-release")
        bad = self.run_app("print('started')", home=other_home)
        self.assertEqual((bad.returncode, bad.stdout), (1, ""), bad.stderr)


if __name__ == "__main__":
    unittest.main()
