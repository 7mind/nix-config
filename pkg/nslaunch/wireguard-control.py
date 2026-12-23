#!/usr/bin/env python3
"""Own the interface and the selected peer for one nslaunch WireGuard profile."""

import argparse
import base64
import fcntl
import hashlib
import json
import os
import random
import re
import signal
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from ipaddress import IPv4Address, IPv4Interface, ip_address, ip_network
from itertools import zip_longest
from pathlib import Path

from nordvpn_wireguard_extractor import ConnectivityChecker, NordVPNConfigExtractor, WireGuardConnectivityChecker, WireGuardPeer
from wireguard_desktop import serve

ALLOWED_IPS = "0.0.0.0/0"
KEEPALIVE_SECONDS = "25"
TRANSPORT_MARK = "51820"
NORD_HOSTNAME = re.compile(r"[a-z0-9][a-z0-9-]*\.nordvpn\.com")
EXIT_LIST_LIMIT = 20
PROBE_TIMEOUT = 8
KERNEL_TIMEOUT = 5
CATALOGUE_TIMEOUT = 15
SEARCH_LIMIT = 12
SEARCH_JOBS = 3
IPV4_SEARCH_PREFIX = 24
IPV6_SEARCH_PREFIX = 64
DNS_PROBE_HOSTNAME = "one.one.one.one"
DNS_PROBE_TIMEOUT = 2


class ExitVerificationFailed(ValueError):
    """The candidate failed and the prior peer was restored."""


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


@dataclass(frozen=True)
class Selection:
    peer: Peer
    hostname: str | None

    def to_record(self):
        data = asdict(self.peer)
        if self.hostname is not None:
            data["hostname"] = self.hostname
        return data


def search_candidates(peers: dict[str, Peer], current: Peer | None) -> list[tuple[str, Peer]]:
    seen_endpoints = {current.endpoint} if current else set()
    seen_keys = {current.public_key} if current else set()
    subnets = {}
    for name, peer in peers.items():
        # Probing an alias of the active peer can move the provider's return path.
        if peer.endpoint in seen_endpoints or peer.public_key in seen_keys:
            continue
        seen_endpoints.add(peer.endpoint)
        seen_keys.add(peer.public_key)
        address = ip_address(peer.endpoint.rpartition(":")[0].strip("[]"))
        prefix = IPV4_SEARCH_PREFIX if address.version == 4 else IPV6_SEARCH_PREFIX
        subnet = ip_network((address, prefix), strict=False)
        subnets.setdefault(subnet, []).append((name, peer))
    ordered = [item for wave in zip_longest(*subnets.values()) for item in wave if item is not None]
    return ordered[:SEARCH_LIMIT]


def run(*command, input_text=None):
    return subprocess.run(command, input=input_text, check=True, timeout=KERNEL_TIMEOUT,
                          stdout=subprocess.PIPE, text=True).stdout


def namespace_mac(namespace: str) -> str:
    digest = hashlib.sha256(f"nslaunch-mac:{namespace}".encode("utf-8")).hexdigest()
    return f"02:{digest[0:2]}:{digest[2:4]}:{digest[4:6]}:{digest[6:8]}:{digest[8:10]}"


class Tunnel:
    def __init__(self, path, *, key_file: Path | None):
        config = json.loads(path.read_text())
        self.namespace = config["namespace"]
        self.namespace_path = Path("/run/netns", self.namespace)
        self.owner_file = Path(config["runtimeDirectory"], "namespace-inode")
        self.interface = config["interface"]
        self.state_directory = Path(config["stateDirectory"])
        self.selection_file = self.state_directory / "selected-peer.json"
        configured_key = Path(config["privateKeyFile"])
        if not configured_key.is_absolute() or configured_key.is_relative_to("/nix/store"):
            raise ValueError("WireGuard private key must be an absolute runtime file, not a Nix store path")
        self.key_file = configured_key if key_file is None else key_file
        self.address = str(IPv4Interface(config["address"]))
        self.resolver = str(IPv4Address(config["dns"]))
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
    def locked(self, *, wait):
        with (self.state_directory / "control.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def selected(self):
        try:
            data = json.loads(self.selection_file.read_text())
        except FileNotFoundError:
            return None
        if not isinstance(data, dict):
            raise ValueError("Invalid stored WireGuard selection")
        hostname = data.pop("hostname", None)
        if hostname is not None and (not isinstance(hostname, str) or not NORD_HOSTNAME.fullmatch(hostname)):
            raise ValueError("Invalid stored NordVPN hostname")
        return Selection(Peer(**data), hostname)

    def save(self, selected):
        if selected is None:
            self.selection_file.unlink(missing_ok=True)
            return
        staging = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.state_directory, mode="w", delete=False) as file:
                staging = Path(file.name)
                json.dump(selected.to_record(), file)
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
        selected = self.selected()
        peer = selected.peer if selected else random.choice(self.defaults)
        run("ip", "netns", "add", self.namespace)
        self.owner_file.write_text(str(self.namespace_path.stat().st_ino))
        self.ip("link", "set", "lo", "up")
        # Provide a deterministic locally-administered MAC so apps deriving a device ID
        # (e.g. Zoom) stay stable across reboots without adding any routable interface.
        self.ip("link", "add", "id0", "address", namespace_mac(self.namespace), "type", "dummy")
        self.ip("link", "set", "id0", "addrgenmode", "none")
        self.ip("link", "set", "id0", "up")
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

    def last_handshake(self, peer):
        if peer is None:
            return None
        handshakes = dict(row.split() for row in self.wg("show", "latest-handshakes").splitlines())
        return int(handshakes.get(peer.public_key, 0))

    def verify_exit(self, peer, url):
        result = subprocess.run(["ip", "netns", "exec", self.namespace, "curl", "--noproxy", "*", "-4",
                                 "--max-time", str(PROBE_TIMEOUT), "--fail", "--silent", "--output", "/dev/null",
                                 "--write-out", "%{http_code}", url],
                                check=False, timeout=PROBE_TIMEOUT + 1, capture_output=True, text=True)
        if not self.last_handshake(peer):
            raise ValueError("No WireGuard handshake with the selected exit")
        if result.returncode != 0 or result.stdout != "200":
            raise ValueError("The selected exit handshook, but the tunnel HTTPS check failed")

    def verify_dns(self, namespace):
        result = subprocess.run(["ip", "netns", "exec", namespace, "dig", "-4", f"@{self.resolver}",
                                 f"+time={DNS_PROBE_TIMEOUT}", "+tries=1", "+short", DNS_PROBE_HOSTNAME, "A"],
                                check=False, timeout=DNS_PROBE_TIMEOUT + 2, capture_output=True, text=True)
        if result.returncode == 0:
            for answer in result.stdout.splitlines():
                try:
                    address = IPv4Address(answer.strip())
                except ValueError:
                    continue
                if address.is_global:
                    return
        raise ValueError(f"DNS check failed through resolver {self.resolver}")

    def verify_quality(self, peer, url):
        self.verify_exit(peer, url)
        self.verify_dns(self.namespace)

    def switch(self, selected, *, verify):
        target = selected.peer if selected else random.choice(self.defaults)
        old = self.current()
        if verify is not None and target == old:
            raise ValueError("The selected exit is already installed")
        try:
            if old is not None:
                self.wg("set", "peer", old.public_key, "remove")
            self.install(target)
            if verify is not None:
                verify(target)
            self.save(selected)
        except (OSError, subprocess.SubprocessError, ValueError, KeyboardInterrupt) as failure:
            try:
                self.wg("set", "peer", target.public_key, "remove")
                if old is not None:
                    self.install(old)
            except (OSError, subprocess.SubprocessError, ValueError) as error:
                raise ValueError(f"Peer switch and rollback failed: {error}") from error
            if verify is not None and not isinstance(failure, KeyboardInterrupt):
                reason = str(failure) if isinstance(failure, ValueError) else "Could not install or verify the selected exit"
                restored = "Previous peer restored" if old is not None else "Sandbox remains offline"
                raise ExitVerificationFailed(f"{reason}. {restored}.") from failure
            raise

    def require_probe_key(self):
        try:
            key_file = self.key_file.open("rb")
        except OSError as error:
            raise ValueError("Could not read the WireGuard private key for exit probes") from error
        with key_file as key:
            result = subprocess.run(["wg", "pubkey"], stdin=key, timeout=KERNEL_TIMEOUT,
                                    capture_output=True, text=True, check=False)
        if result.returncode != 0:
            raise ValueError("The configured WireGuard private key is not valid")
        if result.stdout.strip() != self.wg("show", "public-key").strip():
            raise ValueError("The configured WireGuard key does not match the running interface; restart the namespace service")

    def select_working(self, peers: dict[str, Peer], checker: ConnectivityChecker, verify, report):
        current = self.current()
        self.require_probe_key()
        attempted = 0
        for name, peer in peers.items():
            if peer == current:
                try:
                    verify(peer)
                except (ValueError, subprocess.SubprocessError) as error:
                    report(f"{name} (current): {error}")
                else:
                    return f"{name} {peer.endpoint}: already active and passed the quality checks"
                break
        candidates = search_candidates(peers, current)
        with ThreadPoolExecutor(max_workers=SEARCH_JOBS) as pool:
            for offset in range(0, len(candidates), SEARCH_JOBS):
                batch = candidates[offset:offset + SEARCH_JOBS]
                probes = [WireGuardPeer(peer.endpoint, peer.public_key) for _, peer in batch]
                # Wait until every disposable tunnel in this batch has been torn down.
                results = list(pool.map(checker.check, probes))
                attempted += len(results)
                for (name, peer), result in zip(batch, results):
                    report(f"{name} {peer.endpoint}: {result.detail}")
                for (name, peer), result in zip(batch, results):
                    if not result.reachable:
                        continue
                    try:
                        self.switch(Selection(peer, name), verify=verify)
                    except ExitVerificationFailed as error:
                        report(f"{name} (in the sandbox): {error}")
                        continue
                    return f"{name} {peer.endpoint}: selected after WireGuard, HTTPS and DNS checks"
        raise ValueError(f"No usable exit found after checking {attempted} alternate endpoints; selection unchanged")

    def status(self):
        peer = self.current()
        selected = self.selected()
        return {
            "namespace": self.namespace,
            "selection": selected.to_record() if selected else "configured default",
            "kernelPeer": asdict(peer) if peer else None,
            "lastHandshakeUnix": self.last_handshake(peer),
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


def select_nord(peers, hostname):
    if hostname not in peers:
        raise ValueError("No matching NordVPN hostname in the requested country")
    return Selection(peers[hostname], hostname)


@contextmanager
def catalogue_deadline():
    def expired(_signal, _frame):
        raise TimeoutError("NordVPN catalogue request timed out")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(CATALOGUE_TIMEOUT)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def search_working_exit(tunnel, peers):
    url = WireGuardConnectivityChecker.PROBE_URL
    checker = WireGuardConnectivityChecker(tunnel.key_file, PROBE_TIMEOUT, int(TRANSPORT_MARK), url,
                                           client_address=tunnel.address, extra_check=tunnel.verify_dns)
    return tunnel.select_working(peers, checker, lambda peer: tunnel.verify_quality(peer, url),
                                 lambda message: print(message, file=sys.stderr, flush=True))


def desktop_operation(tunnel, catalogue, operation, *args):
    if not tunnel.nordvpn:
        raise ValueError("NordVPN discovery is not enabled for this profile")
    if operation == "countries":
        with catalogue_deadline():
            return {"countries": catalogue.countries()}
    if operation in ("exits", "select-exit", "select-working-exit"):
        with catalogue_deadline():
            peers = nord_exits(catalogue, args[0])
        if operation == "exits":
            return {"exits": [{"hostname": name, "endpoint": peer.endpoint} for name, peer in peers.items()]}
    try:
        with tunnel.locked(wait=False):
            if operation == "select-working-exit":
                message = search_working_exit(tunnel, peers)
                return {"message": message, "status": tunnel.status()}
            if operation == "select-exit":
                tunnel.switch(select_nord(peers, args[1]),
                              verify=lambda peer: tunnel.verify_quality(peer, WireGuardConnectivityChecker.PROBE_URL))
            return {"status": tunnel.status()}
    except BlockingIOError as error:
        raise ValueError("A WireGuard operation is already in progress") from error
    except subprocess.SubprocessError as error:
        raise ValueError("The sandbox WireGuard operation failed or timed out") from error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    commands = parser.add_subparsers(dest="operation", required=True)
    for operation in ("up", "down", "status", "apply-exit"):
        commands.add_parser(operation)
    server = commands.add_parser("serve")
    server.add_argument("owner")
    server.add_argument("key_credential")
    commands.add_parser("exits").add_argument("country")
    commands.add_parser("select-working-exit").add_argument("country")
    select = commands.add_parser("select-exit")
    select.add_argument("country")
    select.add_argument("hostname")
    manual = commands.add_parser("select-peer")
    manual.add_argument("public_key")
    manual.add_argument("endpoint")
    args = parser.parse_args()

    try:
        if args.operation == "serve":
            key_file = Path(os.environ["CREDENTIALS_DIRECTORY"], args.key_credential)
            tunnel = Tunnel(args.config, key_file=key_file)
            catalogue = NordVPNConfigExtractor()
            serve(args.owner, lambda operation, *arguments: desktop_operation(tunnel, catalogue, operation, *arguments))
            return
        tunnel = Tunnel(args.config, key_file=None)
        if args.operation in ("exits", "select-exit", "select-working-exit"):
            if not tunnel.nordvpn:
                raise ValueError("NordVPN discovery is not enabled for this profile")
            with catalogue_deadline():
                peers = nord_exits(NordVPNConfigExtractor(), args.country)
            if args.operation == "select-working-exit":
                with tunnel.locked(wait=True):
                    result = search_working_exit(tunnel, peers)
                print(result)
                return
            if args.operation == "exits":
                for hostname, peer in list(peers.items())[:EXIT_LIST_LIMIT]:
                    print(f"{hostname}\t{peer.endpoint}")
                return
            selected = select_nord(peers, args.hostname)
        elif args.operation == "select-peer":
            selected = Selection(Peer(args.endpoint, args.public_key), None)
        else:
            selected = None

        with tunnel.locked(wait=True):
            match args.operation:
                case "up":
                    tunnel.up()
                case "down":
                    tunnel.down()
                case "status":
                    print(json.dumps(tunnel.status(), indent=2))
                case "apply-exit" | "select-exit" | "select-peer":
                    tunnel.switch(selected, verify=None)
                    print("Peer configured; use status to inspect the kernel handshake timestamp.")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"nslaunch WireGuard: {error}\n")


if __name__ == "__main__":
    main()
