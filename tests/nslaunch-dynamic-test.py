#!/usr/bin/env python3
"""Unit tests for dynamicd.py, nslaunch_state.py, and manager.py helpers."""

import asyncio
import importlib.util
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest import mock


PKG_DIR = Path(__file__).resolve().parents[1] / "pkg/nslaunch"
sys.path.insert(0, str(PKG_DIR))


def load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, PKG_DIR / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


dynamicd = load_module("nslaunch_test_dynamicd", "dynamicd.py")
nslaunch_state = load_module("nslaunch_test_state", "nslaunch_state.py")
ssh_tunnel = load_module("nslaunch_test_ssh_tunnel", "ssh_tunnel.py")
manager = load_module("nslaunch_test_manager", "manager.py")


class FakeDriver:
    def __init__(self, backend: str):
        self.backend = backend
        self.started: list[str] = []
        self.stopped: list[tuple[str, bool]] = []
        self.fail_on: set[str] = set()
        self.vpn_calls: list[tuple[str, dict]] = []

    def start(self, record):
        if record.name in self.fail_on:
            raise RuntimeError("boom")
        self.started.append(record.name)

    def stop(self, record, purge: bool):
        self.stopped.append((record.name, purge))

    def vpn_op(self, record, request: dict) -> dict:
        self.vpn_calls.append((record.name, request))
        if self.backend == "ts" and request.get("vpnOperation") == "login":
            return {"status": {"state": "NeedsLogin", "exit": None, "choices": [], "defaultExit": ""},
                    "authUrl": "https://login.tailscale.com/a/test123"}
        return {"status": {"state": "Running"}}


class DynamicManagerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.wg = FakeDriver("wg")
        self.ts = FakeDriver("ts")
        self.ssh = FakeDriver("ssh")
        self.config = {
            "socketPath": str(root / "run/control.sock"),
            "stateDir": str(root / "state"),
            "runtimeDir": str(root / "run"),
            "netnsEtcDir": str(root / "etc/netns"),
            "hostName": "test-host",
            "allowedUsers": ["alice", "bob"],
            "declarativeNames": ["nebi", "nord"],
            "slotMin": 32,
            "slotMax": 34,
            "maxPerUser": 3,
            "tailscaleBin": "/bin/false",
            "ts": {"authKeyFile": None, "defaultExitNode": "exit-a"},
            "wg": {"dns": "103.86.96.100", "nordvpn": True},
            "ssh": {"defaultDns": "1.1.1.1"},
        }
        self.mgr = dynamicd.DynamicManager(self.config, wg_driver=self.wg, ts_driver=self.ts, ssh_driver=self.ssh)

    def test_create_list_allowlist_and_destroy(self):
        created = self.mgr.handle_request("alice", {"operation": "create", "name": "research", "backend": "wg"})
        sb = created["sandbox"]
        self.assertEqual(sb["name"], "research")
        self.assertEqual(sb["slot"], 32)
        self.assertEqual(sb["namespace"], "wg-research")
        self.assertTrue(sb["nordvpn"])
        self.assertEqual(self.wg.started, ["research"])

        allowlist = (Path(self.config["runtimeDir"]) / "enter-netns.tsv").read_text()
        self.assertEqual(allowlist, "wg-research\talice\n")

        # Bob cannot see or destroy Alice's sandbox
        self.assertEqual(self.mgr.handle_request("bob", {"operation": "list"})["sandboxes"], [])
        with self.assertRaises(dynamicd.DynamicError):
            self.mgr.handle_request("bob", {"operation": "destroy", "name": "research"})

        # Alice creates a Tailscale sandbox and invokes interactive login
        created_ts = self.mgr.handle_request("alice", {"operation": "create", "name": "work-ts", "backend": "ts"})
        self.assertEqual(created_ts["sandbox"]["slot"], 33)
        login_res = self.mgr.handle_request("alice", {
            "operation": "vpn", "name": "work-ts", "backend": "ts", "vpnOperation": "login",
        })
        self.assertEqual(login_res["authUrl"], "https://login.tailscale.com/a/test123")

        # Alice creates an SSH sandbox too
        created_ssh = self.mgr.handle_request("alice", {"operation": "create", "name": "jump", "backend": "ssh"})
        self.assertEqual(created_ssh["sandbox"]["slot"], 34)
        self.assertEqual(created_ssh["sandbox"]["namespace"], "ssh-jump")
        self.assertEqual(created_ssh["sandbox"]["localPort"], 42034)
        self.assertEqual(self.ssh.started, ["jump"])

        # Max per user enforced
        with self.assertRaisesRegex(dynamicd.DynamicError, "Maximum number"):
            self.mgr.handle_request("alice", {"operation": "create", "name": "fourth", "backend": "wg"})

        # Destroy cleans up registry and allowlist
        self.mgr.handle_request("alice", {"operation": "destroy", "name": "research"})
        self.assertEqual(self.wg.stopped, [("research", True)])
        allowlist = (Path(self.config["runtimeDir"]) / "enter-netns.tsv").read_text()
        self.assertEqual(allowlist, "ssh-jump\talice\nts-work-ts\talice\n")

    def test_rejects_reserved_invalid_and_rolls_back_failed_start(self):
        with self.assertRaisesRegex(dynamicd.DynamicError, "reserved"):
            self.mgr.handle_request("alice", {"operation": "create", "name": "nebi", "backend": "ts"})
        with self.assertRaisesRegex(dynamicd.DynamicError, "lowercase"):
            self.mgr.handle_request("alice", {"operation": "create", "name": "Bad_Name", "backend": "ts"})
        with self.assertRaisesRegex(dynamicd.DynamicError, "not enabled"):
            self.mgr.handle_request("mallory", {"operation": "list"})

        self.wg.fail_on.add("broken")
        with self.assertRaisesRegex(dynamicd.DynamicError, "Could not start"):
            self.mgr.handle_request("alice", {"operation": "create", "name": "broken", "backend": "wg"})
        self.assertEqual(self.mgr.handle_request("alice", {"operation": "list"})["sandboxes"], [])
        self.assertEqual((Path(self.config["runtimeDir"]) / "enter-netns.tsv").read_text(), "")


class UserStateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env_patch = mock.patch.dict(os.environ, {
            "HOME": str(self.root / "home"),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_DATA_HOME": str(self.root / "data"),
            "XDG_RUNTIME_DIR": str(self.root / "runtime"),
        })
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.user = nslaunch_state.current_username()
        self.manifest = {
            "declarativeProfiles": [{
                "name": "nebi",
                "user": self.user,
                "trayColor": "#E66154",
                "tailscale": True,
                "netbird": False,
                "wireguard": False,
                "nordvpn": False,
                "apps": [{"profile": "nebi", "backend": "ts", "appId": "brave", "app": "Brave",
                          "icon": "web-browser", "trayColor": "#E66154", "permissions": {}}],
            }],
            "restoreApps": {
                "nebi": {"brave": {"app": "Brave", "icon": "web-browser", "trayColor": "#E66154",
                                   "panelIcon": True, "showWhileVisible": True, "reopenHidden": False,
                                   "source": "declarative"}},
            },
            "appCatalog": {
                "brave": {
                    "name": "Brave", "icon": "web-browser", "executable": "/bin/brave",
                    "defaultPermissions": {"audio": False, "camera": False, "downloads": None},
                    "readOnlyMounts": [], "slackSignIn": False, "gnomeAppearance": True,
                    "panelIcon": True, "showWhileVisible": True, "reopenHidden": False, "mimeTypes": [],
                },
                "slack": {
                    "name": "Slack", "icon": "slack", "executable": "/bin/slack",
                    "defaultPermissions": {"audio": True, "camera": True, "downloads": None},
                    "readOnlyMounts": [], "slackSignIn": True, "gnomeAppearance": True,
                    "panelIcon": True, "showWhileVisible": True, "reopenHidden": True, "mimeTypes": [],
                },
            },
            "dynamic": {
                "enabled": True, "users": [self.user], "socketPath": "/nonexistent",
                "tsEnabled": True, "wgEnabled": True, "nordvpn": True,
            },
            "launchBin": "/run/current-system/sw/bin/nslaunch",
        }

    def test_merges_declarative_and_dynamic_and_syncs_desktop_files(self):
        live = [{"name": "play", "owner": self.user, "backend": "wg", "slot": 32,
                 "namespace": "wg-play", "nordvpn": True, "createdAt": "2026-12-13T00:00:00Z"}]
        xdg = {
            "version": 1,
            "sandboxes": {
                "play": {
                    "backend": "wg",
                    "trayColor": "#9141AC",
                    "apps": {
                        "brave": {"enabled": True, "permissions": {"audio": False, "camera": False, "downloads": None}},
                        "slack": {"enabled": True, "permissions": {"audio": True, "camera": False, "downloads": None}},
                    },
                }
            },
        }
        nslaunch_state.save_xdg_state(xdg)
        profiles = nslaunch_state.build_desktop_profiles(self.manifest, live, xdg)
        by_name = {p["name"]: p for p in profiles}
        self.assertEqual(by_name["nebi"]["source"], "declarative")
        self.assertEqual(by_name["play"]["source"], "dynamic")
        self.assertEqual(by_name["play"]["trayColor"], "#9141AC")
        self.assertEqual({a["appId"] for a in by_name["play"]["apps"]}, {"brave", "slack"})

        targets = nslaunch_state.build_restore_targets(self.manifest, live, xdg)
        self.assertEqual(targets["play"]["slack"]["trayColor"], "#9141AC")
        self.assertEqual(targets["play"]["slack"]["source"], "dynamic")

        nslaunch_state.sync_desktop_files(self.manifest, live, xdg)
        apps_dir = nslaunch_state.xdg_applications_dir()
        brave_desktop = apps_dir / "nslaunch-dyn-wg-play-brave.desktop"
        slack_desktop = apps_dir / "nslaunch-dyn-wg-play-slack.desktop"
        self.assertTrue(brave_desktop.exists())
        self.assertTrue(slack_desktop.exists())
        self.assertIn("Exec=/run/current-system/sw/bin/nslaunch wg play brave %U", brave_desktop.read_text())
        self.assertIn("StartupWMClass=brave-wg-play", brave_desktop.read_text())

        with mock.patch.object(nslaunch_state, "list_live_dynamic", return_value=live):
            resolved_slack = nslaunch_state.resolve_dynamic_launch(self.manifest, "wg", "play", "slack")
            self.assertEqual(resolved_slack["mode"], "app")
            self.assertEqual(resolved_slack["linkTarget"], "brave")
            self.assertTrue(resolved_slack["permissions"]["audio"])
            self.assertFalse(resolved_slack["permissions"]["camera"])

            resolved_ssh = nslaunch_state.resolve_dynamic_launch(self.manifest, "wg", "play", "ssh")
            self.assertEqual(resolved_ssh["mode"], "network-only")

        # Syncing after removal cleans up .desktop files
        nslaunch_state.sync_desktop_files(self.manifest, [], {"version": 1, "sandboxes": {}})
        self.assertFalse(brave_desktop.exists())
        self.assertFalse(slack_desktop.exists())


class SshTunnelHelpersTest(unittest.TestCase):
    def test_parse_ssh_config_with_includes_and_wildcards(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ssh_dir = root / ".ssh"
            conf_d = ssh_dir / "config.d"
            conf_d.mkdir(parents=True)
            (conf_d / "work.conf").write_text(
                "Host prod-jump\n  HostName 203.0.113.10\n  User ops\n  Port 2222\n"
            )
            (ssh_dir / "config").write_text(
                "Include config.d/*.conf\n"
                "Host *.internal *\n  User ignored\n"
                "Match host foo\n  User matchignored\n"
                "Host home-box lab\n  HostName 198.51.100.5\n  User pavel\n"
            )
            with mock.patch.dict(os.environ, {"HOME": str(root)}):
                hosts = ssh_tunnel.parse_ssh_config()
            by_alias = {h["alias"]: h for h in hosts}
            self.assertEqual([h["alias"] for h in hosts], ["prod-jump", "home-box", "lab"])
            self.assertEqual(by_alias["prod-jump"]["port"], "2222")
            self.assertEqual(by_alias["home-box"]["hostname"], "198.51.100.5")
            self.assertEqual(by_alias["lab"]["user"], "pavel")

    def test_error_classification_and_validation(self):
        self.assertEqual(ssh_tunnel.classify_ssh_error("Host key verification failed.\n")[0], "HostKeyUnknown")
        self.assertEqual(ssh_tunnel.classify_ssh_error("REMOTE HOST IDENTIFICATION HAS CHANGED!\n")[0], "HostKeyChanged")
        self.assertEqual(ssh_tunnel.classify_ssh_error("Permission denied (publickey).\n")[0], "AuthFailed")
        state, _, retry = ssh_tunnel.classify_ssh_error("Connection reset by peer\n")
        self.assertEqual((state, retry), ("Reconnecting", True))
        self.assertEqual(ssh_tunnel.validate_ssh_host("  my-vps  "), "my-vps")
        with self.assertRaises(ValueError):
            ssh_tunnel.validate_ssh_host("-oProxyCommand=evil")
        self.assertEqual(ssh_tunnel.validate_dns_ip("9.9.9.9"), "9.9.9.9")

    def test_dns_over_socks5_roundtrip(self):
        expected_reply = b"\xab\xcd\x81\x80\x00\x01\x00\x01\x00\x00\x00\x00"
        sample_query = b"\xab\xcd\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00"

        async def _run():
            async def _fake_socks(reader, writer):
                greeting = await reader.readexactly(3)
                assert greeting == b"\x05\x01\x00"
                writer.write(b"\x05\x00")
                await writer.drain()
                req = await reader.readexactly(10)
                assert req[:4] == b"\x05\x01\x00\x01"
                assert struct.unpack("!H", req[8:10])[0] == 53
                writer.write(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
                await writer.drain()
                qlen = struct.unpack("!H", await reader.readexactly(2))[0]
                q = await reader.readexactly(qlen)
                assert q == sample_query
                writer.write(struct.pack("!H", len(expected_reply)) + expected_reply)
                await writer.drain()
                writer.close()
                await writer.wait_closed()

            srv = await asyncio.start_server(_fake_socks, "127.0.0.1", 0)
            port = srv.sockets[0].getsockname()[1]
            async with srv:
                return await ssh_tunnel.forward_dns_over_socks5(port, "1.1.1.1", sample_query)

        self.assertEqual(asyncio.run(_run()), expected_reply)


class ManagerHelpersTest(unittest.TestCase):
    def test_helpers(self):
        self.assertEqual(manager.flag_emoji("nl"), "🇳🇱")
        self.assertEqual(manager.pick_unused_color({"#3584E4", "#26A269"}), "#E66100")
        ok, _ = manager.validate_sandbox_name("my-box-1", {"nebi"})
        self.assertTrue(ok)
        ok, err = manager.validate_sandbox_name("nebi", {"nebi"})
        self.assertFalse(ok)
        self.assertIn("already exists", err)
        self.assertIn("45s ago", manager.format_relative_time(1000, now=1045))
        label, cls = manager.summarize_vpn({"tailscale": True}, {"state": "NeedsLogin"}, None)
        self.assertEqual(label, "Sign-in required")
        self.assertEqual(cls, "badge-warning")
        label, cls = manager.summarize_vpn({"ssh": True, "sshHost": "vps"}, None, None, {"state": "Connected", "host": "vps"})
        self.assertEqual((label, cls), ("Connected · vps", "badge-running"))
        label, cls = manager.summarize_vpn({"ssh": True}, None, None, {"state": "HostKeyUnknown"})
        self.assertEqual((label, cls), ("Host key untrusted", "badge-warning"))
        self.assertFalse(manager.validate_ssh_host_input("-bad")[0])
        self.assertTrue(manager.validate_dns_input("1.1.1.1")[0])
        self.assertFalse(manager.validate_dns_input("not-an-ip")[0])


if __name__ == "__main__":
    unittest.main()
