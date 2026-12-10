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
BWRAP = shutil.which("bwrap")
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
                        DBUS_SESSION_BUS_ADDRESS="host-session-bus", DISPLAY=":0", WAYLAND_DISPLAY="",
                        XDG_SESSION_TYPE="x11")

    def run_app(self, code, *args, home=None, netns=NETNS, pass_fds=(), sandbox_options=()):
        return subprocess.run([PYTHON, RUNNER, "--bwrap", BWRAP, "--home", home or self.home,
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
for key in ('SSH_AUTH_SOCK', 'DBUS_SESSION_BUS_ADDRESS', 'DISPLAY', 'XDG_SESSION_TYPE'):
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


if __name__ == "__main__":
    unittest.main()
