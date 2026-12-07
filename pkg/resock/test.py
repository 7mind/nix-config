"""Exercise the CLI against real Unix sockets and the packaged ssh-add."""

import os
import shlex
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path


# SSH_AGENT_IDENTITIES_ANSWER with zero identities, and SSH_AGENT_FAILURE.
EMPTY = b"\x0c\x00\x00\x00\x00"
FAILURE = b"\x05"


@contextmanager
def agent(path, reply):
    path.parent.mkdir(parents=True, exist_ok=True)

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            header = self.request.recv(4, socket.MSG_WAITALL)
            if not header:
                return
            size, = struct.unpack(">I", header)
            if self.request.recv(size, socket.MSG_WAITALL) != b"\x0b":
                raise AssertionError("expected SSH_AGENTC_REQUEST_IDENTITIES")
            if reply is None:
                self.request.recv(1)  # Withhold the reply until ssh-add times out.
            else:
                self.request.sendall(struct.pack(">I", len(reply)) + reply)

    with socketserver.UnixStreamServer(str(path), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        try:
            yield path
        finally:
            server.shutdown()
            worker.join()
            path.unlink()


class ResockTest(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))
        self.root = Path(self.temp)
        self.env = dict(os.environ, HOME=self.temp, XDG_RUNTIME_DIR=self.temp)
        self.env.pop("SSH_AUTH_SOCK", None)

    def run_resock(self, *args, current=None):
        env = self.env if current is None else dict(self.env, SSH_AUTH_SOCK=str(current))
        return subprocess.run([RESOCK, *args], env=env, text=True, capture_output=True, timeout=8)

    def assert_selects(self, result, path):
        self.assertEqual((result.returncode, result.stdout), (0, f"export SSH_AUTH_SOCK={shlex.quote(str(path))}\n"), result.stderr)

    def test_times_out_without_exporting_a_stalled_socket(self):
        with agent(self.root / "current", reply=None) as current:
            result = self.run_resock(current=current)
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)

    def test_agent_refusal_is_not_an_empty_agent(self):
        with agent(self.root / "current", reply=FAILURE) as current:
            result = self.run_resock(current=current)
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)

    def test_keeps_a_responsive_current_agent_even_when_empty(self):
        with agent(self.root / "current", reply=EMPTY) as current:
            self.assert_selects(self.run_resock(current=current), current)

    def test_recovers_an_et_forward_before_local_fallback(self):
        old_dir = self.enterContext(tempfile.TemporaryDirectory(dir="/tmp", prefix="et_forward_sock_"))
        new_dir = self.enterContext(tempfile.TemporaryDirectory(dir="/tmp", prefix="et_forward_sock_"))
        with (agent(Path(old_dir) / "sock", reply=None) as current,
              agent(self.root / "ssh-agent", reply=EMPTY),
              agent(Path(new_dir) / "sock", reply=EMPTY) as live):
            os.utime(current, (1, 1))
            self.assert_selects(self.run_resock(), live)
            self.assert_selects(self.run_resock(current=current), live)

    def test_cleanup_removes_refused_openssh_socket_but_not_unresponsive_et_socket(self):
        openssh = self.root / ".ssh" / "agent" / "orphan"
        openssh.parent.mkdir(parents=True)
        with socket.socket(socket.AF_UNIX) as orphan:
            orphan.bind(str(openssh))
        et_dir = self.enterContext(tempfile.TemporaryDirectory(dir="/tmp", prefix="et_forward_sock_"))
        with (agent(Path(et_dir) / "sock", reply=None) as et,
              agent(openssh.with_name("stalled"), reply=None) as stalled):
            result = self.run_resock("--clean-dead")
            self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
            self.assertTrue(et.is_socket())
            self.assertTrue(stalled.is_socket())
        self.assertFalse(openssh.exists())


if __name__ == "__main__":
    RESOCK = sys.argv.pop(1)
    if list(Path("/tmp").glob("ssh-*/agent.*")) or list(Path("/tmp").glob("et_forward_sock_*/sock")):
        sys.exit("Run the resock tests in an isolated /tmp without forwarded agents")
    unittest.main()
