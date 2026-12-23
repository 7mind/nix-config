#!/usr/bin/env python3
import contextlib
import copy
import importlib.util
import io
import json
from pathlib import Path
import socket
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "pkg/nslaunch/tailscale-control.py"
spec = importlib.util.spec_from_file_location("control", SCRIPT)
control = importlib.util.module_from_spec(spec)
spec.loader.exec_module(control)


def fixture():
    return {"BackendState": "Stopped", "AuthURL": "private-auth-url", "Peer": {
        "peer-one": {"ID": "one", "DNSName": "gateway.test.", "Online": True,
                     "ExitNodeOption": True, "TailscaleIPs": ["100.64.1.1"]},
        "peer-two": {"ID": "two", "DNSName": "offline.test.", "Online": False,
                     "ExitNodeOption": True, "TailscaleIPs": ["100.64.1.2"]},
        "peer-three": {"ID": "three", "HostName": "non-exit", "Online": True,
                       "ExitNodeOption": False, "TailscaleIPs": ["100.64.1.3"]},
    }}


class FakeClient:
    def __init__(self):
        self.observed = fixture()
        self.commands = []
        self.saved_exit = None
        self.fail_up = False

    def status(self):
        return copy.deepcopy(self.observed)

    def run(self, *args):
        self.commands.append(args)
        if args and args[0] == "up":
            if len(args) > 1:
                raise control.ControlError(
                    "changing settings via 'tailscale up' requires mentioning all non-default flags"
                )
            if self.fail_up:
                raise control.ControlError("test up failed")
            self.observed["BackendState"] = "Running"
            if self.saved_exit is not None:
                self.observed["ExitNodeStatus"] = self.saved_exit
        elif args == ("down",):
            self.observed["BackendState"] = "Stopped"
            self.saved_exit = self.observed.pop("ExitNodeStatus", None)
        elif args != ("set", "--exit-node=100.64.1.1"):
            raise AssertionError(args)


class ControlTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.lock = Path(directory.name) / "lock"
        self.client = FakeClient()

    def invoke(self, op, **args):
        return control.operation({"operation": op, **args}, self.client, "config-default", self.lock)

    def test_status_only_projects_owned_fields(self):
        view = self.invoke("status")
        self.assertEqual(view["state"], "Stopped")
        self.assertIsNone(view["exit"])
        self.assertEqual([peer["id"] for peer in view["choices"]], ["one", "two"])
        self.assertNotIn("private-auth-url", json.dumps(view))
        self.assertFalse(self.lock.exists())

    def test_connect_and_disconnect_return_fresh_observed_state(self):
        self.assertEqual(self.invoke("connect")["state"], "Running")
        self.assertEqual(self.invoke("disconnect")["state"], "Stopped")
        self.assertEqual(self.client.commands, [("up",), ("down",)])

    def test_reconnect_cycles_only_the_connected_sandbox_and_preserves_exit(self):
        self.client.observed.update(BackendState="Running", ExitNodeStatus={"ID": "one", "Online": True})
        result = self.invoke("reconnect")
        self.assertEqual(self.client.commands, [("down",), ("up",)])
        self.assertEqual(result["state"], "Running")
        self.assertEqual(result["exit"], {"id": "one", "online": True})

    def test_failed_reconnect_is_not_reported_as_connected(self):
        self.client.observed["BackendState"] = "Running"
        self.client.fail_up = True
        with self.assertRaisesRegex(control.ControlError, "test up failed"):
            self.invoke("reconnect")
        self.assertEqual(self.invoke("status")["state"], "Stopped")

    def test_reconnect_does_not_run_on_an_unenrolled_client(self):
        self.client.observed["BackendState"] = "NeedsLogin"
        with self.assertRaisesRegex(control.ControlError, "not connected"):
            self.invoke("reconnect")
        self.assertEqual(self.client.commands, [])

    def test_exit_choice_is_not_reported_until_observed(self):
        self.client.observed["BackendState"] = "Running"
        self.assertIsNone(self.invoke("select-exit", id="one")["exit"])
        self.assertEqual(self.client.commands, [("set", "--exit-node=100.64.1.1")])
        self.client.observed["ExitNodeStatus"] = {"ID": "one", "Online": True}
        self.assertEqual(self.invoke("status")["exit"], {"id": "one", "online": True})

    def test_refuses_unavailable_exit_and_unrecognized_request(self):
        self.client.observed["BackendState"] = "Running"
        for target in ("two", "three", "not-offered"):
            with self.assertRaisesRegex(control.ControlError, "no longer available"):
                self.invoke("select-exit", id=target)
        for request in ({"operation": "login"}, {"operation": "connect", "args": []}):
            with self.assertRaisesRegex(control.ControlError, "Unsupported"):
                control.operation(request, self.client, "config-default", self.lock)
        self.assertEqual(self.client.commands, [])

    def test_rejects_malformed_or_oversized_socket_messages(self):
        for data in (b"{}", b"{} trailing\n", b"[]\n", b" " * control.REQUEST_LIMIT + b"\n"):
            source, target = socket.socketpair()
            with source, target:
                source.sendall(data)
                source.shutdown(socket.SHUT_WR)
                with self.assertRaises((control.ControlError, ValueError)):
                    control.read_message(target, control.REQUEST_LIMIT)

    def test_tailscale_run_logs_stderr_without_exposing_it_to_caller(self):
        with tempfile.TemporaryDirectory() as directory:
            failing = Path(directory) / "fake-tailscale"
            failing.write_text("#!/bin/sh\necho 'secret diagnostic detail' >&2\nexit 1\n")
            failing.chmod(0o755)
            client = control.Tailscale(str(failing), "/nonexistent.sock")
            stderr_capture = io.StringIO()
            with contextlib.redirect_stderr(stderr_capture):
                with self.assertRaises(control.ControlError) as raised:
                    client.run("up")
            self.assertNotIn("secret diagnostic detail", str(raised.exception))
            self.assertIn("secret diagnostic detail", stderr_capture.getvalue())


if __name__ == "__main__":
    unittest.main()
