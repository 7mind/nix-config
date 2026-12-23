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
desktop_links = load_module("nslaunch_test_desktop_links", "desktop_links.py")
nslaunch_status = load_module("nslaunch_test_status", "nslaunch_status.py")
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
                    "defaultPermissions": {"audio": False, "camera": False},
                    "readOnlyMounts": [], "browserSignIn": None, "gnomeAppearance": True,
                    "panelIcon": True, "showWhileVisible": True, "reopenHidden": False, "mimeTypes": [],
                },
                "firefox": {
                    "name": "Firefox", "icon": "firefox", "executable": "/bin/firefox",
                    "defaultPermissions": {"audio": False, "camera": False},
                    "readOnlyMounts": [], "browserSignIn": None, "gnomeAppearance": True,
                    "panelIcon": True, "showWhileVisible": True, "reopenHidden": False, "mimeTypes": [],
                },
                "slack": {
                    "name": "Slack", "icon": "slack", "executable": "/bin/slack",
                    "defaultPermissions": {"audio": True, "camera": True},
                    "readOnlyMounts": [], "browserSignIn": "slack", "gnomeAppearance": True,
                    "panelIcon": True, "showWhileVisible": True, "reopenHidden": True, "mimeTypes": [],
                },
                "zoom": {
                    "name": "Zoom", "icon": "zoom", "executable": "/bin/zoom",
                    "defaultPermissions": {"audio": True, "camera": True},
                    "readOnlyMounts": [], "browserSignIn": "zoom", "gnomeAppearance": False,
                    "panelIcon": True, "showWhileVisible": True, "reopenHidden": False, "mimeTypes": [],
                },
                "ghostty": {
                    "name": "Ghostty", "icon": "ghostty", "executable": "/bin/ghostty",
                    "defaultPermissions": {"audio": False, "camera": False},
                    "readOnlyMounts": [{"source": "/home/u/.config/ghostty", "target": "/mnt/ghostty-config/ghostty"}],
                    "browserSignIn": None, "gnomeAppearance": False,
                    "panelIcon": True, "showWhileVisible": True, "reopenHidden": False, "mimeTypes": [],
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
            self.assertEqual(resolved_slack["linkRoutes"], "slack-web:brave")
            self.assertTrue(resolved_slack["permissions"]["audio"])
            self.assertFalse(resolved_slack["permissions"]["camera"])
            self.assertTrue(resolved_slack["shareDownloads"])
            self.assertEqual(resolved_slack["readOnlyMounts"], [])
            self.assertEqual(resolved_slack["readWriteMounts"], [])

            resolved_brave = nslaunch_state.resolve_dynamic_launch(self.manifest, "wg", "play", "brave")
            self.assertEqual(resolved_brave["linkRoutes"], "slack-callback:slack")

            resolved_ssh = nslaunch_state.resolve_dynamic_launch(self.manifest, "wg", "play", "ssh")
            self.assertEqual(resolved_ssh["mode"], "network-only")

        # Dynamic sandbox with Firefox only + Zoom + Slack + custom RO/RW mounts + shareDownloads disabled
        xdg_multi = {
            "version": 1,
            "sandboxes": {
                "play": {
                    "backend": "wg",
                    "trayColor": "#9141AC",
                    "shareDownloads": False,
                    "mounts": {
                        "readOnly": [{"source": "/srv/ref", "target": "/mnt/ref"}],
                        "readWrite": [{"source": "/srv/work", "target": "/mnt/work"}],
                    },
                    "apps": {
                        "brave": {"enabled": False, "permissions": {"audio": False, "camera": False}},
                        "firefox": {"enabled": True, "permissions": {"audio": False, "camera": False}},
                        "slack": {"enabled": True, "permissions": {"audio": True, "camera": False}},
                        "zoom": {"enabled": True, "permissions": {"audio": True, "camera": True}},
                        "ghostty": {"enabled": True, "permissions": {"audio": False, "camera": False}},
                    },
                }
            },
        }
        nslaunch_state.save_xdg_state(xdg_multi)
        with mock.patch.object(nslaunch_state, "list_live_dynamic", return_value=live):
            resolved_zoom = nslaunch_state.resolve_dynamic_launch(self.manifest, "wg", "play", "zoom")
            self.assertEqual(resolved_zoom["linkRoutes"], "zoom-web:firefox")
            self.assertFalse(resolved_zoom["shareDownloads"])
            self.assertEqual(resolved_zoom["readOnlyMounts"], [{"source": "/srv/ref", "target": "/mnt/ref"}])
            self.assertEqual(resolved_zoom["readWriteMounts"], [{"source": "/srv/work", "target": "/mnt/work"}])
            resolved_ghostty = nslaunch_state.resolve_dynamic_launch(self.manifest, "wg", "play", "ghostty")
            self.assertEqual(
                resolved_ghostty["readOnlyMounts"],
                [
                    {"source": "/srv/ref", "target": "/mnt/ref"},
                    {"source": "/home/u/.config/ghostty", "target": "/mnt/ghostty-config/ghostty"},
                ],
            )
            resolved_ff = nslaunch_state.resolve_dynamic_launch(self.manifest, "wg", "play", "firefox")
            self.assertEqual(set(resolved_ff["linkRoutes"].split(",")), {"slack-callback:slack", "zoom-callback:zoom"})

        # Mount normalization rejects overlaps, non-/mnt targets, and overlaps with reserved app mounts
        with self.assertRaises(ValueError):
            nslaunch_state.normalize_mounts({"readOnly": [{"source": "/srv/a", "target": "/home/sandbox/a"}]})
        with self.assertRaises(ValueError):
            nslaunch_state.normalize_mounts({
                "readOnly": [{"source": "/srv/a", "target": "/mnt/shared"}],
                "readWrite": [{"source": "/srv/b", "target": "/mnt/shared/nested"}],
            })
        with self.assertRaises(ValueError):
            nslaunch_state.normalize_mounts(
                {"readOnly": [{"source": "/srv/a", "target": "/mnt/ghostty-config"}]},
                reserved_targets=["/mnt/ghostty-config/ghostty"],
            )

        # Syncing after removal cleans up .desktop files
        nslaunch_state.sync_desktop_files(self.manifest, [], {"version": 1, "sandboxes": {}})
        self.assertFalse(brave_desktop.exists())
        self.assertFalse(slack_desktop.exists())

    def test_autostart_collects_declarative_and_dynamic_skips_running_and_passes_start_hidden(self):
        live = [{"name": "play", "owner": self.user, "backend": "wg", "slot": 32,
                 "namespace": "wg-play", "nordvpn": True, "createdAt": "2026-12-13T00:00:00Z"}]
        manifest = json.loads(json.dumps(self.manifest))
        manifest["declarativeProfiles"][0]["apps"] = [
            {"profile": "nebi", "backend": "ts", "namespace": "tsbrave", "appId": "brave", "app": "Brave",
             "icon": "web-browser", "trayColor": "#E66154", "permissions": {}, "autostart": True, "startHidden": True},
            {"profile": "nebi", "backend": "ts", "namespace": "tsbrave", "appId": "zoom", "app": "Zoom",
             "icon": "zoom", "trayColor": "#E66154", "permissions": {}, "autostart": True, "startHidden": False},
        ]
        xdg = {
            "version": 1,
            "sandboxes": {
                "play": {
                    "backend": "wg",
                    "apps": {
                        "brave": {"enabled": True, "permissions": {"audio": False, "camera": False}, "autostart": True, "startHidden": True},
                        "slack": {"enabled": True, "permissions": {"audio": True, "camera": False}, "autostart": False, "startHidden": True},
                    },
                }
            },
        }
        nslaunch_state.save_xdg_state(xdg)
        netns_dir = self.root / "netns"
        netns_dir.mkdir()
        (netns_dir / "tsbrave").touch()
        (netns_dir / "wg-play").touch()

        spawned = []

        def fake_spawn(argv, **_kwargs):
            spawned.append(argv)

        with mock.patch.object(nslaunch_state, "list_live_dynamic", return_value=live), \
             nslaunch_status.running_app(Path(os.environ["XDG_RUNTIME_DIR"]) / "nslaunch",
                                         os.getpid(), "nebi", "ts", "zoom", "Zoom", start_hidden=True):
            # Verify startHidden propagates through nslaunch_status.restore_state
            state = nslaunch_status.restore_state(
                Path(os.environ["XDG_RUNTIME_DIR"]) / "nslaunch",
                {"nebi": {"zoom": {"app": "Zoom", "icon": "zoom", "reopenHidden": False,
                                   "panelIcon": True, "showWhileVisible": True, "trayColor": "#E66154"}}},
                [os.getpid()],
            )
            self.assertEqual(len(state["running"]), 1)
            self.assertTrue(state["running"][0]["startHidden"])

            res = nslaunch_state.run_autostart(manifest, wait_timeout=0.0, netns_root=netns_dir, spawn=fake_spawn)

        self.assertEqual(spawned, [
            ["/run/current-system/sw/bin/nslaunch", "--start-hidden", "ts", "nebi", "brave"],
            ["/run/current-system/sw/bin/nslaunch", "--start-hidden", "wg", "play", "brave"],
        ])
        self.assertEqual(len(res["launched"]), 2)
        self.assertEqual([(s["profile"], s["appId"], s["reason"]) for s in res["skipped"]],
                         [("nebi", "zoom", "already-running")])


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


class DesktopLinksTest(unittest.TestCase):
    def test_policies_accept_expected_sign_in_and_callback_uris_and_reject_unsafe_ones(self):
        self.assertTrue(desktop_links.allowed_uri("https://google.zoom.us/client_google_signin?code=1", "zoom-web"))
        self.assertTrue(desktop_links.allowed_uri("https://zoom.us/client_apple_signin?reqId=abc", "zoom-web"))
        self.assertTrue(desktop_links.allowed_uri("https://acme.zoomgov.com/saml/login", "zoom-web"))
        self.assertTrue(desktop_links.allowed_uri("https://zoom.com/signin", "zoom-web"))
        self.assertTrue(desktop_links.allowed_uri("https://accounts.google.com/o/oauth2/v2/auth?client_id=1", "zoom-web"))
        self.assertFalse(desktop_links.allowed_uri("https://accounts.google.com/o/oauth2/v2/auth?client_id=1", "slack-web"))
        self.assertFalse(desktop_links.allowed_uri("http://", "zoom-web"))
        self.assertFalse(desktop_links.allowed_uri("http://zoom.us/signin", "zoom-web"))
        self.assertFalse(desktop_links.allowed_uri("https://zoom.us.evil.invalid/signin", "zoom-web"))
        self.assertFalse(desktop_links.allowed_uri("https://user@zoom.us/signin", "zoom-web"))
        self.assertFalse(desktop_links.allowed_uri("https://zoom.us:8443/signin", "zoom-web"))
        self.assertFalse(desktop_links.allowed_uri("zoommtg://zoom.us/google?code=1", "zoom-web"))

        self.assertTrue(desktop_links.allowed_uri("zoommtg://zoom.us/google?code=abc", "zoom-callback"))
        self.assertTrue(desktop_links.allowed_uri("zoomus://zoom.us/router?page=x", "zoom-callback"))
        self.assertTrue(desktop_links.allowed_uri("Zoomus://zoom.us/router?page=x", "zoom-callback"))
        self.assertFalse(desktop_links.allowed_uri("https://zoom.us/signin", "zoom-callback"))
        self.assertFalse(desktop_links.allowed_uri("slack://open?code=1", "zoom-callback"))
        self.assertFalse(desktop_links.allowed_uri("file:///etc/passwd", "zoom-callback"))

        self.assertTrue(desktop_links.allowed_uri("https://app.slack.com/signin", "slack-web"))
        self.assertTrue(desktop_links.allowed_uri("slack://open?code=1", "slack-callback"))
        self.assertFalse(desktop_links.allowed_uri("zoommtg://zoom.us/google", "slack-callback"))

    def test_namespace_mac_is_deterministic_locally_administered_and_distinct(self):
        mac_a = dynamicd.namespace_mac("wg-nord")
        mac_b = dynamicd.namespace_mac("wg-nord")
        mac_c = dynamicd.namespace_mac("tsbrave")
        self.assertEqual(mac_a, mac_b)
        self.assertNotEqual(mac_a, mac_c)
        self.assertRegex(mac_a, r"^02:[0-9a-f]{2}(:[0-9a-f]{2}){4}$")
        self.assertRegex(mac_c, r"^02:[0-9a-f]{2}(:[0-9a-f]{2}){4}$")

    def test_select_target_routes_multi_callbacks_and_prefers_running_browser(self):
        with tempfile.TemporaryDirectory() as td:
            runtime = Path(td)
            browser_routes = desktop_links.parse_routes("zoom-web:brave,zoom-web:chromium,zoom-web:firefox")
            self.assertEqual(
                desktop_links.select_target("https://google.zoom.us/client_google_signin", browser_routes, runtime, "ssh", "work"),
                "brave",
            )
            # When Firefox is already running in that sandbox, prefer it over cold Brave.
            active = [nslaunch_status.ActiveApp(123, "1", "work", "ssh", "Firefox", "firefox")]
            with mock.patch.object(desktop_links, "active_apps", return_value=active):
                self.assertEqual(
                    desktop_links.select_target("https://google.zoom.us/client_google_signin", browser_routes, runtime, "ssh", "work"),
                    "firefox",
                )
            # Browser with both Slack and Zoom callbacks dispatches each scheme to its own app.
            cb_routes = desktop_links.parse_routes("slack-callback:slack,zoom-callback:zoom")
            self.assertEqual(
                desktop_links.select_target("slack://open?code=1", cb_routes, runtime, "wg", "nord"),
                "slack",
            )
            self.assertEqual(
                desktop_links.select_target("zoommtg://zoom.us/google?code=1", cb_routes, runtime, "wg", "nord"),
                "zoom",
            )
            self.assertIsNone(desktop_links.select_target("https://zoom.us/signin", cb_routes, runtime, "wg", "nord"))

    def test_ssh_backend_is_accepted_by_broker_cli(self):
        self.assertIn("ssh", desktop_links.BACKENDS)
        with self.assertRaises(ValueError):
            desktop_links.parse_routes("unknown-policy:brave")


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
        self.assertEqual(manager.suggest_mount_target("/home/user/work/docs/"), "/mnt/docs")
        self.assertEqual(manager.suggest_mount_target("relative/path"), "")
        self.assertTrue(manager.validate_mount_entry("/srv/docs", "/mnt/docs", ["/mnt/other"])[0])
        self.assertFalse(manager.validate_mount_entry("/srv/docs", "/mnt/other/sub", ["/mnt/other"])[0])
        self.assertFalse(manager.validate_mount_entry("/srv/docs", "/mnt/../etc", [])[0])
        self.assertFalse(manager.validate_mount_entry("rel", "/mnt/docs", [])[0])
        with tempfile.TemporaryDirectory() as td:
            real_dir = Path(td) / "real"
            real_dir.mkdir()
            link = Path(td) / "link"
            link.symlink_to(real_dir)
            self.assertTrue(manager.validate_mount_entry(str(real_dir), "/mnt/real", [], check_exists=True)[0])
            self.assertFalse(manager.validate_mount_entry(str(link), "/mnt/link", [], check_exists=True)[0])
            self.assertFalse(manager.validate_mount_entry(str(Path(td) / "missing"), "/mnt/miss", [], check_exists=True)[0])


if __name__ == "__main__":
    unittest.main()
