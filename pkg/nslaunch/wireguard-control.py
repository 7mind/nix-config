#!/usr/bin/env python3
"""Own the interface and the selected peer for one nslaunch WireGuard profile."""

import argparse
import base64
import fcntl
import json
import os
import random
import re
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from ipaddress import IPv4Address, IPv4Interface, ip_address
from pathlib import Path

from nordvpn_wireguard_extractor import NordVPNConfigExtractor

ALLOWED_IPS = "0.0.0.0/0"
KEEPALIVE_SECONDS = "25"
TRANSPORT_MARK = "51820"
NORD_HOSTNAME = re.compile(r"[a-z0-9][a-z0-9-]*\.nordvpn\.com")
EXIT_LIST_LIMIT = 20


@dataclass(frozen=True)
class Peer:
    endpoint: str
    public_key: str

    def __post_init__(self):
        host, separator, port = self.endpoint.rpartition(":")
        bracketed = host.startswith("[") and host.endswith("]")
        address = ip_address(host[1:-1] if bracketed else host)
        if (bracketed != (address.version == 6) or "%" in host or not separator
                or not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535):
            raise ValueError("WireGuard endpoint must be a numeric IP address and port")
        decoded = base64.b64decode(self.public_key, validate=True)
        if len(decoded) != 32 or not any(decoded) or base64.b64encode(decoded).decode() != self.public_key:
            raise ValueError("Invalid WireGuard peer public key")


def run(*command, input_text=None):
    return subprocess.run(command, input=input_text, check=True, stdout=subprocess.PIPE, text=True).stdout


class Tunnel:
    def __init__(self, path):
        config = json.loads(path.read_text())
        self.namespace = config["namespace"]
        self.namespace_path = Path("/run/netns", self.namespace)
        self.owner_file = Path(config["runtimeDirectory"], "namespace-inode")
        self.interface = config["interface"]
        self.state_directory = Path(config["stateDirectory"])
        self.selection_file = self.state_directory / "selected-peer.json"
        self.key_file = Path(config["privateKeyFile"])
        if not self.key_file.is_absolute() or self.key_file.is_relative_to("/nix/store"):
            raise ValueError("WireGuard private key must be an absolute runtime file, not a Nix store path")
        self.address = str(IPv4Interface(config["address"]))
        IPv4Address(config["dns"])
        self.defaults = [Peer(endpoint, config["peerPublicKey"]) for endpoint in config["peerEndpoints"]]
        if not self.defaults:
            raise ValueError("At least one default WireGuard endpoint is required")
        self.nordvpn = config["nordvpn"]

    def ip(self, *args):
        return run("ip", "-n", self.namespace, *args)

    def wg(self, *args):
        op, *rest = args
        return run("ip", "netns", "exec", self.namespace, "wg", op, self.interface, *rest)

    @contextmanager
    def locked(self):
        with (self.state_directory / "control.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def selected(self):
        try:
            return Peer(**json.loads(self.selection_file.read_text()))
        except FileNotFoundError:
            return None

    def save(self, peer):
        if peer is None:
            self.selection_file.unlink(missing_ok=True)
            return
        staging = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.state_directory, mode="w", delete=False) as file:
                staging = Path(file.name)
                json.dump(asdict(peer), file)
                file.flush()
                os.fsync(file.fileno())
            staging.replace(self.selection_file)
        finally:
            if staging is not None:
                staging.unlink(missing_ok=True)

    def install(self, peer):
        self.wg("set", "peer", peer.public_key, "endpoint", peer.endpoint,
                "allowed-ips", ALLOWED_IPS, "persistent-keepalive", KEEPALIVE_SECONDS)
        if self.wg("show", "peers").split() != [peer.public_key]:
            raise ValueError("Kernel did not install the requested WireGuard peer")

    def require_owned_namespace(self):
        try:
            inode = int(self.owner_file.read_text())
        except FileNotFoundError as error:
            raise ValueError(f"No active WireGuard namespace {self.namespace}") from error
        if self.namespace_path.stat().st_ino != inode:
            raise ValueError(f"Refusing to operate on an unowned namespace: {self.namespace}")

    def up(self):
        peer = self.selected() or random.choice(self.defaults)
        run("ip", "netns", "add", self.namespace)
        self.owner_file.write_text(str(self.namespace_path.stat().st_ino))
        self.ip("link", "set", "lo", "up")
        # The link is registered in the target netns; its UDP socket is born in the host.
        run("ip", "link", "add", "name", self.interface, "netns", self.namespace, "type", "wireguard")
        run("ip", "netns", "exec", self.namespace, "nft", "-f", "-", input_text=f"""
            table inet nslaunch_wg {{
                chain output {{
                    type filter hook output priority 100; policy drop;
                    oifname {{ "lo", "{self.interface}" }} accept
                    reject with icmpx type admin-prohibited
                }}
                chain forward {{
                    type filter hook forward priority 100; policy drop;
                }}
            }}
        """)
        self.wg("set", "private-key", str(self.key_file), "fwmark", TRANSPORT_MARK)
        self.install(peer)
        self.ip("addr", "add", self.address, "dev", self.interface)
        self.ip("link", "set", self.interface, "up")
        self.ip("route", "add", "default", "dev", self.interface)

    def down(self):
        if not self.owner_file.exists() or not self.namespace_path.exists():
            return
        self.require_owned_namespace()
        links = json.loads(self.ip("-j", "link", "show"))
        if any(link["ifname"] == self.interface for link in links):
            self.ip("link", "del", self.interface)
        run("ip", "netns", "del", self.namespace)

    def current(self):
        self.require_owned_namespace()
        endpoints = self.wg("show", "endpoints").splitlines()
        if not endpoints:
            return None
        if len(endpoints) != 1:
            raise ValueError("Expected at most one peer on the managed WireGuard interface")
        key, endpoint = endpoints[0].split()
        return Peer(endpoint, key)

    def switch(self, selected):
        target = selected or random.choice(self.defaults)
        old = self.current()
        if old is not None:
            self.wg("set", "peer", old.public_key, "remove")
        try:
            self.install(target)
            self.save(selected)
        except (OSError, subprocess.SubprocessError, ValueError):
            try:
                self.wg("set", "peer", target.public_key, "remove")
                if old is not None:
                    self.install(old)
            except (OSError, subprocess.SubprocessError, ValueError) as error:
                raise ValueError(f"Peer switch and rollback failed: {error}") from error
            raise

    def status(self):
        peer = self.current()
        selected = self.selected()
        handshakes = dict(row.split() for row in self.wg("show", "latest-handshakes").splitlines())
        return {
            "namespace": self.namespace,
            "selection": asdict(selected) if selected else "configured default",
            "kernelPeer": asdict(peer) if peer else None,
            "lastHandshakeUnix": int(handshakes.get(peer.public_key, 0)) if peer else None,
        }


def nord_exits(catalogue, country):
    peers = {}
    for candidate in catalogue.discover_peers(country):
        if not NORD_HOSTNAME.fullmatch(candidate.hostname):
            raise ValueError("NordVPN returned an invalid server hostname")
        peer = Peer(candidate.peer.endpoint, candidate.peer.public_key)
        if peers.setdefault(candidate.hostname, peer) != peer:
            raise ValueError(f"Conflicting NordVPN records for {candidate.hostname}")
    return peers


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    commands = parser.add_subparsers(dest="operation", required=True)
    for operation in ("up", "down", "status", "apply-exit"):
        commands.add_parser(operation)
    commands.add_parser("exits").add_argument("country")
    select = commands.add_parser("select-exit")
    select.add_argument("country")
    select.add_argument("hostname")
    manual = commands.add_parser("select-peer")
    manual.add_argument("public_key")
    manual.add_argument("endpoint")
    args = parser.parse_args()

    try:
        tunnel = Tunnel(args.config)
        if args.operation in ("exits", "select-exit"):
            if not tunnel.nordvpn:
                raise ValueError("NordVPN discovery is not enabled for this profile")
            peers = nord_exits(NordVPNConfigExtractor(), args.country)
            if args.operation == "exits":
                for hostname, peer in list(peers.items())[:EXIT_LIST_LIMIT]:
                    print(f"{hostname}\t{peer.endpoint}")
                return
            if args.hostname not in peers:
                raise ValueError(f"No matching NordVPN hostname in country '{args.country}'")
            selected = peers[args.hostname]
        elif args.operation == "select-peer":
            selected = Peer(args.endpoint, args.public_key)
        else:
            selected = None

        with tunnel.locked():
            match args.operation:
                case "up":
                    tunnel.up()
                case "down":
                    tunnel.down()
                case "status":
                    print(json.dumps(tunnel.status(), indent=2))
                case "apply-exit" | "select-exit" | "select-peer":
                    tunnel.switch(selected)
                    print("Peer configured; use status to inspect the kernel handshake timestamp.")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"nslaunch WireGuard: {error}\n")


if __name__ == "__main__":
    main()
