#!/usr/bin/env python3
"""Privileged host daemon managing dynamic nslaunch network namespaces and VPN backends."""

import argparse
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time


REQUEST_LIMIT = 8192
REPLY_LIMIT = 1024 * 1024
IO_TIMEOUT = 10
SEARCH_REPLY_TIMEOUT = 25 * 60
DEFAULT_REPLY_TIMEOUT = 90
NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,23}$")
URL_PATTERN = re.compile(r"https://[^\s\"'<>]+")

NSSWITCH_CONTENT = """passwd: files
group: files
shadow: files
hosts: files dns
networks: files
services: files
protocols: files
"""


def _load_sibling(module_name: str, filename: str):
    path = Path(__file__).with_name(filename)
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load sibling module {filename}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


class DynamicError(ValueError):
    """Domain error surfaced directly to the desktop caller."""


@dataclass(frozen=True)
class SandboxRecord:
    name: str
    owner: str
    backend: str
    slot: int
    namespace: str
    created_at: str

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "owner": self.owner,
            "backend": self.backend,
            "slot": self.slot,
            "namespace": self.namespace,
            "createdAt": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "SandboxRecord":
        return cls(
            name=str(data["name"]),
            owner=str(data["owner"]),
            backend=str(data["backend"]),
            slot=int(data["slot"]),
            namespace=str(data["namespace"]),
            created_at=str(data.get("createdAt", "")),
        )


def atomic_write_text(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as tmp:
            staging = Path(tmp.name)
            os.chmod(tmp.fileno(), mode)
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        staging.replace(path)
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


def write_resolver_files(netns_etc_dir: Path, namespace: str, resolver: str) -> None:
    target_dir = netns_etc_dir / namespace
    target_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(target_dir, 0o755)
    resolv = f"nameserver {resolver}\noptions timeout:2 attempts:2\n"
    atomic_write_text(target_dir / "resolv.conf", resolv, 0o644)
    atomic_write_text(target_dir / "nsswitch.conf", NSSWITCH_CONTENT, 0o644)


def remove_tree(path: Path) -> None:
    if path.exists() or path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)


def run_cmd(*args: str, input_text: str | None = None, timeout: int = 15, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        input=input_text,
        timeout=timeout,
        check=check,
        stdin=subprocess.DEVNULL if input_text is None else None,
        capture_output=True,
        text=True,
    )


class WireGuardDriver:
    def __init__(self, template: dict, state_dir: Path, runtime_dir: Path, netns_etc_dir: Path):
        self.template = template
        self.state_dir = state_dir
        self.runtime_dir = runtime_dir
        self.netns_etc_dir = netns_etc_dir
        self._wg_mod = _load_sibling("nslaunch_wg_control", "wireguard-control.py")
        from nordvpn_wireguard_extractor import NordVPNConfigExtractor

        self._catalogue_cls = NordVPNConfigExtractor

    def _sandbox_dirs(self, record: SandboxRecord) -> tuple[Path, Path, Path]:
        state = self.state_dir / record.namespace
        runtime = self.runtime_dir / record.namespace
        config_path = state / "config.json"
        return state, runtime, config_path

    def _ensure_config(self, record: SandboxRecord) -> Path:
        state, runtime, config_path = self._sandbox_dirs(record)
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(state, 0o700)
        os.chmod(runtime, 0o700)
        settings = {
            **self.template,
            "namespace": record.namespace,
            "interface": f"wg-{record.slot}",
            "stateDirectory": str(state),
            "runtimeDirectory": str(runtime),
        }
        atomic_write_text(config_path, json.dumps(settings, indent=2) + "\n", 0o600)
        write_resolver_files(self.netns_etc_dir, record.namespace, self.template["dns"])
        return config_path

    def _tunnel(self, record: SandboxRecord):
        config_path = self._ensure_config(record)
        return self._wg_mod.Tunnel(config_path, key_file=None)

    def start(self, record: SandboxRecord) -> None:
        tunnel = self._tunnel(record)
        with tunnel.locked(wait=True):
            try:
                tunnel.require_owned_namespace()
                return
            except ValueError:
                pass
            if tunnel.namespace_path.exists():
                run_cmd("ip", "netns", "del", record.namespace, check=False)
            tunnel.up()

    def stop(self, record: SandboxRecord, purge: bool) -> None:
        state, runtime, config_path = self._sandbox_dirs(record)
        if config_path.exists():
            try:
                tunnel = self._wg_mod.Tunnel(config_path, key_file=None)
                with tunnel.locked(wait=True):
                    tunnel.down()
            except (OSError, ValueError, subprocess.SubprocessError):
                run_cmd("ip", "netns", "del", record.namespace, check=False)
        else:
            run_cmd("ip", "netns", "del", record.namespace, check=False)
        remove_tree(self.netns_etc_dir / record.namespace)
        remove_tree(runtime)
        if purge:
            remove_tree(state)

    def vpn_op(self, record: SandboxRecord, request: dict) -> dict:
        op = request.get("vpnOperation")
        if op not in ("status", "countries", "exits", "select-exit", "select-working-exit", "apply-exit"):
            raise DynamicError("Unsupported WireGuard operation")
        tunnel = self._tunnel(record)
        if op == "apply-exit":
            try:
                with tunnel.locked(wait=False):
                    tunnel.switch(None, verify=None)
                    return {"status": tunnel.status(), "message": "Restored configured default exit"}
            except BlockingIOError as error:
                raise DynamicError("A WireGuard operation is already in progress") from error
        args = []
        if op in ("exits", "select-working-exit"):
            country = request.get("country")
            if not isinstance(country, str) or not country:
                raise DynamicError("Country code is required")
            args = [country]
        elif op == "select-exit":
            country = request.get("country")
            hostname = request.get("hostname")
            if not isinstance(country, str) or not isinstance(hostname, str) or not country or not hostname:
                raise DynamicError("Country code and hostname are required")
            args = [country, hostname]
        if op == "status" and not self.template.get("nordvpn", False):
            with tunnel.locked(wait=False):
                return {"status": tunnel.status()}
        catalogue = self._catalogue_cls()
        try:
            return self._wg_mod.desktop_operation(tunnel, catalogue, op, *args)
        except (ValueError, TimeoutError) as error:
            raise DynamicError(str(error)) from error


class TailscaleDriver:
    def __init__(self, template: dict, state_dir: Path, runtime_dir: Path, netns_etc_dir: Path,
                 host_name: str, tailscale_bin: str, unit_prefix: str):
        self.template = template
        self.state_dir = state_dir
        self.runtime_dir = runtime_dir
        self.netns_etc_dir = netns_etc_dir
        self.host_name = host_name
        self.tailscale_bin = tailscale_bin
        self.unit_prefix = unit_prefix
        self._ts_mod = _load_sibling("nslaunch_ts_control", "tailscale-control.py")

    def _layout(self, record: SandboxRecord) -> dict:
        slot = record.slot
        state = self.state_dir / record.namespace
        runtime = self.runtime_dir / record.namespace
        return {
            "namespace": record.namespace,
            "tunnel": f"ts-{slot}",
            "host_if": f"veth-ts-{slot}",
            "host_addr": f"10.206.0.{slot * 4 + 1}",
            "ns_addr": f"10.206.0.{slot * 4 + 2}",
            "port": 41700 + slot,
            "state": state,
            "runtime": runtime,
            "socket": runtime / "tailscaled.sock",
            "lock": runtime / "nsmaint.lock",
            "bootstrap_resolv": runtime / "bootstrap-resolv.conf",
            "env_file": runtime / "daemon.env",
            "unit": f"{self.unit_prefix}{record.name}.service",
            "hostname": f"{self.host_name}-{record.name}",
            "default_exit": self.template.get("defaultExitNode") or "",
        }

    def _setup_namespace(self, layout: dict) -> None:
        ns = layout["namespace"]
        host_if = layout["host_if"]
        run_cmd("ip", "link", "del", host_if, check=False)
        run_cmd("ip", "netns", "del", ns, check=False)
        run_cmd("ip", "netns", "add", ns)
        nft_rules = f"""
table inet nslaunch_ts {{
  chain output {{
    type filter hook output priority 100; policy drop;
    meta skuid 0 accept
    oifname "{layout['tunnel']}" counter accept
    counter reject with icmpx type admin-prohibited
  }}
  chain forward {{
    type filter hook forward priority 100; policy drop;
  }}
}}
"""
        run_cmd("ip", "netns", "exec", ns, "nft", "-f", "-", input_text=nft_rules)
        run_cmd("ip", "link", "add", host_if, "type", "veth", "peer", "name", "uplink", "netns", ns)
        run_cmd("ip", "addr", "add", f"{layout['host_addr']}/30", "dev", host_if)
        run_cmd("ip", "link", "set", host_if, "up")
        run_cmd("ip", "-n", ns, "addr", "add", f"{layout['ns_addr']}/30", "dev", "uplink")
        run_cmd("ip", "-n", ns, "link", "set", "uplink", "up")
        run_cmd("ip", "-n", ns, "link", "set", "lo", "up")
        run_cmd("ip", "-n", ns, "route", "add", "default", "via", layout["host_addr"])
        run_cmd("ip", "netns", "exec", ns, "sysctl", "-q", "-w", "net.ipv4.conf.all.rp_filter=2")

    def _wait_for_socket(self, socket_path: Path, timeout_s: float = 15.0) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if socket_path.exists():
                return True
            time.sleep(0.25)
        return socket_path.exists()

    def _auto_enroll_if_configured(self, layout: dict) -> None:
        key_file = self.template.get("authKeyFile")
        if not key_file or not os.access(key_file, os.R_OK):
            return
        client = self._ts_mod.Tailscale(self.tailscale_bin, str(layout["socket"]))
        try:
            status = client.status()
        except self._ts_mod.ControlError:
            return
        if status.get("BackendState") in ("Running", "Stopped"):
            return
        run_cmd(
            self.tailscale_bin,
            f"--socket={layout['socket']}",
            "up",
            f"--auth-key=file:{key_file}",
            f"--hostname={layout['hostname']}",
            "--accept-dns",
            "--timeout=10s",
            check=False,
            timeout=15,
        )
        default_exit = layout["default_exit"]
        if default_exit:
            try:
                if client.status().get("BackendState") == "Running":
                    run_cmd(
                        self.tailscale_bin,
                        f"--socket={layout['socket']}",
                        "set",
                        f"--exit-node={default_exit}",
                        "--accept-dns=true",
                        check=False,
                        timeout=10,
                    )
            except self._ts_mod.ControlError:
                pass

    def start(self, record: SandboxRecord) -> None:
        layout = self._layout(record)
        layout["state"].mkdir(mode=0o700, parents=True, exist_ok=True)
        layout["runtime"].mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(layout["state"], 0o700)
        os.chmod(layout["runtime"], 0o700)
        write_resolver_files(self.netns_etc_dir, record.namespace, "100.100.100.100")
        bootstrap_resolver = self.template.get("bootstrapResolver", "1.1.1.1")
        atomic_write_text(
            layout["bootstrap_resolv"],
            f"nameserver {bootstrap_resolver}\noptions use-vc timeout:2 attempts:2\n",
            0o644,
        )
        env_text = (
            f"TUN={layout['tunnel']}\n"
            f"PORT={layout['port']}\n"
            f"STATE_DIR={layout['state']}\n"
            f"SOCKET={layout['socket']}\n"
        )
        atomic_write_text(layout["env_file"], env_text, 0o600)

        active = run_cmd("systemctl", "is-active", "--quiet", layout["unit"], check=False).returncode == 0
        ns_path = Path("/run/netns", record.namespace)
        if active and ns_path.exists():
            return

        if active:
            run_cmd("systemctl", "stop", layout["unit"], check=False, timeout=20)
        self._setup_namespace(layout)
        run_cmd("systemctl", "start", layout["unit"], timeout=25)
        if not self._wait_for_socket(layout["socket"]):
            raise DynamicError(f"Tailscale daemon socket did not appear for {record.name}")
        self._auto_enroll_if_configured(layout)

    def stop(self, record: SandboxRecord, purge: bool) -> None:
        layout = self._layout(record)
        if purge and layout["socket"].exists():
            run_cmd(
                self.tailscale_bin,
                f"--socket={layout['socket']}",
                "logout",
                check=False,
                timeout=8,
            )
        run_cmd("systemctl", "stop", layout["unit"], check=False, timeout=20)
        run_cmd("ip", "link", "del", layout["host_if"], check=False)
        run_cmd("ip", "netns", "del", record.namespace, check=False)
        remove_tree(self.netns_etc_dir / record.namespace)
        remove_tree(layout["runtime"])
        if purge:
            remove_tree(layout["state"])

    def _interactive_login(self, layout: dict) -> dict:
        client = self._ts_mod.Tailscale(self.tailscale_bin, str(layout["socket"]))
        status = client.status()
        auth_url = status.get("AuthURL") or ""
        if status.get("BackendState") == "Running":
            return {"status": self._ts_mod.view(status, layout["default_exit"]), "authUrl": None}
        if not auth_url:
            proc = subprocess.Popen(
                [
                    self.tailscale_bin,
                    f"--socket={layout['socket']}",
                    "up",
                    f"--hostname={layout['hostname']}",
                    "--accept-dns",
                    "--timeout=4s",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            captured = ""
            try:
                out, err = proc.communicate(timeout=8)
                captured = f"{out}\n{err}"
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    out, err = proc.communicate(timeout=2)
                    captured = f"{out}\n{err}"
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()
            status = client.status()
            auth_url = status.get("AuthURL") or ""
            if not auth_url:
                match = URL_PATTERN.search(captured)
                if match:
                    auth_url = match.group(0)
        return {
            "status": self._ts_mod.view(status, layout["default_exit"]),
            "authUrl": auth_url or None,
        }

    def vpn_op(self, record: SandboxRecord, request: dict) -> dict:
        layout = self._layout(record)
        op = request.get("vpnOperation")
        if op == "login":
            try:
                return self._interactive_login(layout)
            except self._ts_mod.ControlError as error:
                raise DynamicError(str(error)) from error
        if op == "apply-exit":
            default_exit = layout["default_exit"]
            if not default_exit:
                raise DynamicError("No default Tailscale exit node is configured")
            client = self._ts_mod.Tailscale(self.tailscale_bin, str(layout["socket"]))
            try:
                client.run("set", f"--exit-node={default_exit}", "--accept-dns=true")
                return {"status": self._ts_mod.view(client.status(), default_exit)}
            except self._ts_mod.ControlError as error:
                raise DynamicError(str(error)) from error
        ts_request = {"operation": op}
        if op == "select-exit" and "id" in request:
            ts_request["id"] = request["id"]
        client = self._ts_mod.Tailscale(self.tailscale_bin, str(layout["socket"]))
        try:
            return {"status": self._ts_mod.operation(ts_request, client, layout["default_exit"], layout["lock"])}
        except self._ts_mod.ControlError as error:
            raise DynamicError(str(error)) from error


class DynamicManager:
    def __init__(self, config: dict, *, wg_driver=None, ts_driver=None):
        self.config = config
        self.state_dir = Path(config["stateDir"])
        self.runtime_dir = Path(config["runtimeDir"])
        self.netns_etc_dir = Path(config["netnsEtcDir"])
        self.registry_file = self.state_dir / "sandboxes.json"
        self.allowlist_file = self.runtime_dir / "enter-netns.tsv"
        self.allowed_users = set(config.get("allowedUsers", []))
        self.declarative_names = set(config.get("declarativeNames", []))
        self.slot_min = int(config.get("slotMin", 32))
        self.slot_max = int(config.get("slotMax", 63))
        self.max_per_user = int(config.get("maxPerUser", 16))
        self._registry_lock = threading.Lock()
        self._sandbox_locks: dict[str, threading.Lock] = {}
        self._records: dict[str, SandboxRecord] = {}

        self.wg_driver = wg_driver
        if self.wg_driver is None and config.get("wg") is not None:
            self.wg_driver = WireGuardDriver(config["wg"], self.state_dir, self.runtime_dir, self.netns_etc_dir)

        self.ts_driver = ts_driver
        if self.ts_driver is None and config.get("ts") is not None:
            self.ts_driver = TailscaleDriver(
                config["ts"],
                self.state_dir,
                self.runtime_dir,
                self.netns_etc_dir,
                config.get("hostName", "host"),
                config["tailscaleBin"],
                config.get("tailscaledUnitPrefix", "nslaunch-dyn-tailscaled@"),
            )

        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.runtime_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        os.chmod(self.runtime_dir, 0o755)
        self._load_registry()

    def _sandbox_lock(self, name: str) -> threading.Lock:
        with self._registry_lock:
            lock = self._sandbox_locks.get(name)
            if lock is None:
                lock = threading.Lock()
                self._sandbox_locks[name] = lock
            return lock

    def _driver_for(self, backend: str):
        if backend == "wg" and self.wg_driver is not None:
            return self.wg_driver
        if backend == "ts" and self.ts_driver is not None:
            return self.ts_driver
        raise DynamicError(f"Backend {backend!r} is not enabled for dynamic sandboxes")

    def _load_registry(self) -> None:
        if not self.registry_file.exists():
            self._records = {}
            self._write_allowlist()
            return
        raw = json.loads(self.registry_file.read_text())
        entries = raw.get("sandboxes", {})
        if not isinstance(entries, dict):
            raise ValueError("Invalid dynamic sandboxes registry")
        self._records = {name: SandboxRecord.from_dict(item) for name, item in entries.items()}
        self._write_allowlist()

    def _save_registry(self) -> None:
        payload = {
            "version": 1,
            "sandboxes": {name: rec.to_dict() for name, rec in sorted(self._records.items())},
        }
        atomic_write_text(self.registry_file, json.dumps(payload, indent=2) + "\n", 0o600)
        self._write_allowlist()

    def _write_allowlist(self) -> None:
        lines = [f"{rec.namespace}\t{rec.owner}\n" for _, rec in sorted(self._records.items())]
        atomic_write_text(self.allowlist_file, "".join(lines), 0o644)

    def _serialize_for_user(self, record: SandboxRecord) -> dict:
        item = record.to_dict()
        item["nordvpn"] = record.backend == "wg" and bool((self.config.get("wg") or {}).get("nordvpn", False))
        item["dns"] = (
            "100.100.100.100" if record.backend == "ts" else (self.config.get("wg") or {}).get("dns", "")
        )
        return item

    def reconcile(self) -> None:
        with self._registry_lock:
            records = list(self._records.values())
            self._write_allowlist()
        for record in records:
            try:
                driver = self._driver_for(record.backend)
                driver.start(record)
            except Exception as error:
                print(f"nslaunch-dynamicd: failed to restore {record.name}: {error}", file=sys.stderr, flush=True)

    def shutdown(self) -> None:
        with self._registry_lock:
            records = list(self._records.values())
        for record in records:
            try:
                driver = self._driver_for(record.backend)
                driver.stop(record, purge=False)
            except Exception as error:
                print(f"nslaunch-dynamicd: failed to stop {record.name}: {error}", file=sys.stderr, flush=True)

    def _allocate_slot(self) -> int:
        used = {rec.slot for rec in self._records.values()}
        for slot in range(self.slot_min, self.slot_max + 1):
            if slot not in used:
                return slot
        raise DynamicError("No free dynamic sandbox slots remain on this host")

    def list_sandboxes(self, owner: str) -> dict:
        with self._registry_lock:
            items = [
                self._serialize_for_user(rec)
                for _, rec in sorted(self._records.items())
                if rec.owner == owner
            ]
        return {"sandboxes": items}

    def create_sandbox(self, owner: str, name: str, backend: str) -> dict:
        if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
            raise DynamicError("Sandbox name must be 1–24 lowercase letters, digits, or hyphens")
        if backend not in ("ts", "wg"):
            raise DynamicError("Backend must be 'ts' or 'wg'")
        driver = self._driver_for(backend)

        with self._registry_lock:
            if name in self.declarative_names:
                raise DynamicError(f"Name '{name}' is reserved by a declarative NixOS profile")
            if name in self._records:
                raise DynamicError(f"Sandbox '{name}' already exists")
            owned = sum(1 for rec in self._records.values() if rec.owner == owner)
            if owned >= self.max_per_user:
                raise DynamicError(f"Maximum number of dynamic sandboxes ({self.max_per_user}) reached")
            slot = self._allocate_slot()
            record = SandboxRecord(
                name=name,
                owner=owner,
                backend=backend,
                slot=slot,
                namespace=f"{backend}-{name}",
                created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
            self._records[name] = record
            self._save_registry()

        lock = self._sandbox_lock(name)
        with lock:
            try:
                driver.start(record)
            except Exception as error:
                try:
                    driver.stop(record, purge=True)
                except Exception:
                    pass
                with self._registry_lock:
                    self._records.pop(name, None)
                    self._save_registry()
                if isinstance(error, DynamicError):
                    raise
                raise DynamicError(f"Could not start dynamic sandbox '{name}': {error}") from error
        return {"sandbox": self._serialize_for_user(record)}

    def destroy_sandbox(self, owner: str, name: str) -> dict:
        if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
            raise DynamicError("Invalid sandbox name")
        with self._registry_lock:
            record = self._records.get(name)
            if record is None or record.owner != owner:
                raise DynamicError(f"Dynamic sandbox '{name}' not found")
        driver = self._driver_for(record.backend)
        lock = self._sandbox_lock(name)
        with lock:
            with self._registry_lock:
                current = self._records.get(name)
                if current is None or current.owner != owner:
                    raise DynamicError(f"Dynamic sandbox '{name}' not found")
                self._records.pop(name, None)
                self._save_registry()
            driver.stop(record, purge=True)
        return {"destroyed": name}

    def vpn_request(self, owner: str, request: dict) -> dict:
        name = request.get("name")
        backend = request.get("backend")
        if not isinstance(name, str) or not isinstance(backend, str):
            raise DynamicError("Sandbox name and backend are required")
        with self._registry_lock:
            record = self._records.get(name)
            if record is None or record.owner != owner or record.backend != backend:
                raise DynamicError(f"Dynamic sandbox '{name}' ({backend}) not found")
        driver = self._driver_for(record.backend)
        if request.get("vpnOperation") in ("countries", "exits"):
            return driver.vpn_op(record, request)
        with self._sandbox_lock(name):
            with self._registry_lock:
                if name not in self._records:
                    raise DynamicError(f"Dynamic sandbox '{name}' was destroyed")
            return driver.vpn_op(record, request)

    def handle_request(self, owner: str, request: dict) -> dict:
        if owner not in self.allowed_users:
            raise DynamicError("Dynamic sandboxes are not enabled for this user")
        op = request.get("operation")
        if op == "list":
            return self.list_sandboxes(owner)
        if op == "create":
            return self.create_sandbox(owner, request.get("name"), request.get("backend"))
        if op == "destroy":
            return self.destroy_sandbox(owner, request.get("name"))
        if op == "vpn":
            return self.vpn_request(owner, request)
        raise DynamicError("Unsupported dynamic sandbox request")


def read_message(connection: socket.socket, limit: int) -> dict:
    with connection.makefile("rb") as stream:
        line = stream.readline(limit + 1)
    if not line.endswith(b"\n") or len(line) > limit:
        raise DynamicError("Invalid dynamic control message length")
    message = json.loads(line)
    if not isinstance(message, dict):
        raise DynamicError("Invalid dynamic control message")
    return message


def send_message(connection: socket.socket, message: dict) -> None:
    connection.sendall(json.dumps(message, ensure_ascii=True).encode() + b"\n")


class DynamicUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, socket_path: str, manager: DynamicManager):
        self.manager = manager
        super().__init__(socket_path, DynamicHandler)


class DynamicHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        conn: socket.socket = self.request
        conn.settimeout(IO_TIMEOUT)
        try:
            _, peer_uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if peer_uid == 0:
                raise DynamicError("Dynamic sandbox requests must run as an authorized desktop user")
            try:
                owner = pwd.getpwuid(peer_uid).pw_name
            except KeyError as error:
                raise DynamicError("Unknown desktop user") from error
            request = read_message(conn, REQUEST_LIMIT)
            reply = self.server.manager.handle_request(owner, request)
            send_message(conn, reply)
        except DynamicError as error:
            try:
                send_message(conn, {"error": str(error)})
            except OSError:
                pass
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            print(f"nslaunch-dynamicd: internal error: {error}", file=sys.stderr, flush=True)
            try:
                send_message(conn, {"error": "Dynamic sandbox service operation failed"})
            except OSError:
                pass


def exchange(socket_path: str, request: dict, timeout: int = DEFAULT_REPLY_TIMEOUT) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(timeout)
        conn.connect(socket_path)
        send_message(conn, request)
        return read_message(conn, REPLY_LIMIT)


def _sd_notify(state: str) -> None:
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(state.encode(), addr)
    except OSError:
        pass


def serve_daemon(config_path: Path) -> int:
    config = json.loads(config_path.read_text())
    manager = DynamicManager(config)
    manager.reconcile()

    socket_path = Path(config["socketPath"])
    socket_path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    if socket_path.exists():
        socket_path.unlink()

    server = DynamicUnixServer(str(socket_path), manager)
    os.chmod(socket_path, 0o666)
    _sd_notify("READY=1")

    def _stop(_signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        socket_path.unlink(missing_ok=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    srv = sub.add_parser("serve")
    srv.add_argument("config", type=Path)
    req = sub.add_parser("request")
    req.add_argument("socket")
    req.add_argument("payload")
    req.add_argument("--long-timeout", action="store_true")
    args = parser.parse_args()

    if args.mode == "serve":
        return serve_daemon(args.config)
    try:
        payload = json.loads(args.payload)
        timeout = SEARCH_REPLY_TIMEOUT if args.long_timeout else DEFAULT_REPLY_TIMEOUT
        reply = exchange(args.socket, payload, timeout=timeout)
    except (OSError, ValueError, DynamicError) as error:
        reply = {"error": str(error) if isinstance(error, DynamicError) else "Dynamic sandbox service is unavailable"}
    print(json.dumps(reply))
    return 1 if "error" in reply else 0


if __name__ == "__main__":
    sys.exit(main())
