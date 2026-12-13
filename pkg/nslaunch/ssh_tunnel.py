#!/usr/bin/env python3
"""User-side SSH SOCKS5 tunnel supervisor, tun2socks runner, and DNS-over-TCP proxy."""

import argparse
import asyncio
import glob
import importlib.util
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time


BACKOFF_SECONDS = (1, 2, 5, 10)
DNS_TIMEOUT = 5.0
HOST_KEY_SCAN_TIMEOUT = 8


def _load_sibling(module_name: str, filename: str):
    path = Path(__file__).with_name(filename)
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load sibling module {filename}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _home_dir() -> Path:
    home = os.environ.get("HOME", "")
    if home.startswith("/"):
        return Path(home)
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def _xdg_dir(env_name: str, fallback_rel: str) -> Path:
    raw = os.environ.get(env_name, "")
    if raw.startswith("/"):
        return Path(raw)
    return _home_dir() / fallback_rel


def status_file_path(name: str) -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if not runtime.startswith("/"):
        raise ValueError("An absolute XDG_RUNTIME_DIR is required")
    return Path(runtime) / "nslaunch" / f"ssh-{name}.status.json"


def atomic_write_json(path: Path, data: dict, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as tmp:
            staging = Path(tmp.name)
            os.chmod(tmp.fileno(), mode)
            json.dump(data, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
        staging.replace(path)
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


def validate_ssh_host(host: str) -> str:
    if not isinstance(host, str):
        raise ValueError("SSH host must be a string")
    cleaned = host.strip()
    if not cleaned or len(cleaned) > 255:
        raise ValueError("SSH host must be 1–255 characters")
    if cleaned.startswith("-") or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError("SSH host contains invalid characters")
    return cleaned


def validate_dns_ip(dns: str | None, default: str = "1.1.1.1") -> str:
    if dns is None or dns == "":
        return str(IPv4Address(default))
    return str(IPv4Address(str(dns).strip()))


def parse_ssh_config(config_path: Path | None = None) -> list[dict]:
    """Parse non-wildcard Host aliases from ~/.ssh/config and Include files."""
    ssh_dir = _home_dir() / ".ssh"
    root = config_path if config_path is not None else (ssh_dir / "config")
    hosts: dict[str, dict] = {}
    order: list[str] = []
    visited: set[Path] = set()

    def _parse_file(path: Path) -> None:
        try:
            resolved = path.resolve(strict=True)
        except OSError:
            return
        if resolved in visited or not resolved.is_file():
            return
        visited.add(resolved)
        try:
            lines = resolved.read_text(errors="replace").splitlines()
        except OSError:
            return

        current_aliases: list[str] = []
        in_match = False
        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            # Split key and value (handles both whitespace and '=')
            if "=" in line and (not any(c.isspace() for c in line.split("=", 1)[0])):
                key, value = line.split("=", 1)
                key = key.strip().lower()
                value = value.strip()
            else:
                parts = line.split(None, 1)
                if len(parts) < 2:
                    continue
                key, value = parts[0].lower(), parts[1].strip()

            if key == "include":
                try:
                    patterns = shlex.split(value)
                except ValueError:
                    patterns = value.split()
                for pattern in patterns:
                    expanded = os.path.expanduser(pattern)
                    if not os.path.isabs(expanded):
                        expanded = str(ssh_dir / expanded)
                    for match_path in sorted(glob.glob(expanded)):
                        _parse_file(Path(match_path))
                continue
            if key == "match":
                current_aliases = []
                in_match = True
                continue
            if key == "host":
                in_match = False
                try:
                    tokens = shlex.split(value)
                except ValueError:
                    tokens = value.split()
                current_aliases = []
                for token in tokens:
                    if not token or any(ch in token for ch in ("*", "?", "!")):
                        continue
                    current_aliases.append(token)
                    if token not in hosts:
                        hosts[token] = {"alias": token, "hostname": "", "user": "", "port": "", "proxyJump": ""}
                        order.append(token)
                continue
            if in_match or not current_aliases:
                continue
            field_map = {
                "hostname": "hostname",
                "user": "user",
                "port": "port",
                "proxyjump": "proxyJump",
            }
            if key in field_map:
                field = field_map[key]
                clean_val = value.strip("\"'")
                for alias in current_aliases:
                    if not hosts[alias][field]:
                        hosts[alias][field] = clean_val

    _parse_file(root)
    return [hosts[alias] for alias in order]


def resolve_ssh_target(ssh_bin: str, host: str) -> tuple[str, int]:
    clean = validate_ssh_host(host)
    proc = subprocess.run(
        [ssh_bin, "-G", "--", clean],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    hostname = clean
    port = 22
    for line in proc.stdout.splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        if parts[0] == "hostname":
            hostname = parts[1].strip()
        elif parts[0] == "port":
            try:
                port = int(parts[1].strip())
            except ValueError:
                pass
    return hostname, port


def inspect_host_key(ssh_bin: str, keyscan_bin: str, keygen_bin: str, host: str) -> dict:
    hostname, port = resolve_ssh_target(ssh_bin, host)
    scan = subprocess.run(
        [keyscan_bin, "-T", "5", "-p", str(port), "--", hostname],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=HOST_KEY_SCAN_TIMEOUT + 2,
        check=False,
    )
    key_lines = [line.strip() for line in scan.stdout.splitlines() if line.strip() and not line.strip().startswith("#")]
    if not key_lines:
        err = (scan.stderr or "").strip()
        raise ValueError(err or f"Could not fetch host key from {hostname}:{port}")
    fp = subprocess.run(
        [keygen_bin, "-lf", "-"],
        input="\n".join(key_lines) + "\n",
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    fingerprints = [line.strip() for line in fp.stdout.splitlines() if line.strip()]
    return {
        "host": host,
        "hostname": hostname,
        "port": port,
        "fingerprints": fingerprints,
        "lines": key_lines,
    }


def trust_host_key(ssh_bin: str, keyscan_bin: str, keygen_bin: str, host: str,
                   known_hosts_path: Path | None = None) -> dict:
    info = inspect_host_key(ssh_bin, keyscan_bin, keygen_bin, host)
    kh_path = known_hosts_path if known_hosts_path is not None else (_home_dir() / ".ssh" / "known_hosts")
    kh_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    existing = set()
    if kh_path.exists():
        existing = {line.strip() for line in kh_path.read_text(errors="replace").splitlines() if line.strip()}
    to_add = [line for line in info["lines"] if line not in existing]
    if to_add:
        fd = os.open(kh_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as fh:
            for line in to_add:
                fh.write(line + "\n")
    return {"trusted": True, "added": len(to_add), **{k: info[k] for k in ("host", "hostname", "port", "fingerprints")}}


def build_servfail(query: bytes) -> bytes:
    if len(query) < 12:
        return b""
    txid = query[:2]
    rd = query[2] & 0x01
    flags_hi = 0x80 | rd  # QR=1, Opcode=0, RD preserved
    flags_lo = 0x82       # RA=1, RCODE=2 (SERVFAIL)
    return txid + bytes([flags_hi, flags_lo]) + b"\x00\x00\x00\x00\x00\x00\x00\x00"


async def forward_dns_over_socks5(socks_port: int, dns_ip: str, query: bytes, timeout: float = DNS_TIMEOUT) -> bytes:
    """Send one raw DNS message as RFC 1035 TCP/53 through a local SOCKS5 proxy."""
    if len(query) < 12:
        return b""
    reader = writer = None
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", socks_port), timeout=timeout)
        # SOCKS5 greeting: version 5, 1 method, no-auth (0x00)
        writer.write(b"\x05\x01\x00")
        await asyncio.wait_for(writer.drain(), timeout=timeout)
        greeting = await asyncio.wait_for(reader.readexactly(2), timeout=timeout)
        if greeting != b"\x05\x00":
            return build_servfail(query)

        # SOCKS5 CONNECT to IPv4 dns_ip:53
        packed_ip = IPv4Address(dns_ip).packed
        writer.write(b"\x05\x01\x00\x01" + packed_ip + struct.pack("!H", 53))
        await asyncio.wait_for(writer.drain(), timeout=timeout)
        head = await asyncio.wait_for(reader.readexactly(4), timeout=timeout)
        if head[0] != 5 or head[1] != 0:
            return build_servfail(query)
        atyp = head[3]
        if atyp == 1:
            await asyncio.wait_for(reader.readexactly(4 + 2), timeout=timeout)
        elif atyp == 4:
            await asyncio.wait_for(reader.readexactly(16 + 2), timeout=timeout)
        elif atyp == 3:
            name_len = (await asyncio.wait_for(reader.readexactly(1), timeout=timeout))[0]
            await asyncio.wait_for(reader.readexactly(name_len + 2), timeout=timeout)
        else:
            return build_servfail(query)

        # RFC 1035 TCP DNS query: 2-byte big-endian length prefix + message
        writer.write(struct.pack("!H", len(query)) + query)
        await asyncio.wait_for(writer.drain(), timeout=timeout)
        resp_len = struct.unpack("!H", await asyncio.wait_for(reader.readexactly(2), timeout=timeout))[0]
        if resp_len < 12:
            return build_servfail(query)
        return await asyncio.wait_for(reader.readexactly(resp_len), timeout=timeout)
    except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError):
        return build_servfail(query)
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass


def classify_ssh_error(stderr_text: str) -> tuple[str, str, bool]:
    """Return (state, summary_message, should_retry)."""
    lines = [line.strip() for line in stderr_text.splitlines() if line.strip()]
    summary = lines[-1] if lines else "SSH connection closed"
    lower = stderr_text.lower()
    if "remote host identification has changed" in lower:
        return "HostKeyChanged", "Remote host key changed; inspect ~/.ssh/known_hosts", False
    if "host key verification failed" in lower:
        return "HostKeyUnknown", "Host key is not yet trusted in ~/.ssh/known_hosts", False
    if "permission denied" in lower or "no more authentication methods" in lower:
        return "AuthFailed", summary, False
    return "Reconnecting", summary, True


def load_sandbox_ssh_config(name: str, default_dns: str) -> tuple[str, str]:
    cfg_path = _xdg_dir("XDG_CONFIG_HOME", ".config") / "nslaunch" / "sandboxes.json"
    data = json.loads(cfg_path.read_text())
    entry = (data.get("sandboxes") or {}).get(name) or {}
    host = validate_ssh_host(entry.get("sshHost") or "")
    dns = validate_dns_ip(entry.get("sshDns"), default=default_dns)
    return host, dns


class UdpDnsProtocol(asyncio.DatagramProtocol):
    def __init__(self, get_target):
        self._get_target = get_target
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data: bytes, addr):
        asyncio.create_task(self._handle(data, addr))

    async def _handle(self, data: bytes, addr):
        socks_port, dns_ip = self._get_target()
        reply = await forward_dns_over_socks5(socks_port, dns_ip, data)
        if reply and self.transport is not None:
            try:
                self.transport.sendto(reply, addr)
            except OSError:
                pass


async def handle_tcp_dns(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, get_target):
    try:
        while True:
            try:
                hdr = await asyncio.wait_for(reader.readexactly(2), timeout=DNS_TIMEOUT)
            except (asyncio.IncompleteReadError, asyncio.TimeoutError):
                break
            length = struct.unpack("!H", hdr)[0]
            if length < 12 or length > 65535:
                break
            query = await asyncio.wait_for(reader.readexactly(length), timeout=DNS_TIMEOUT)
            socks_port, dns_ip = get_target()
            reply = await forward_dns_over_socks5(socks_port, dns_ip, query)
            if not reply:
                break
            writer.write(struct.pack("!H", len(reply)) + reply)
            await asyncio.wait_for(writer.drain(), timeout=DNS_TIMEOUT)
    except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError):
        pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass


async def run_supervisor(name: str, socket_path: str, ssh_bin: str, tun2socks_bin: str) -> int:
    dyn_mod = _load_sibling("nslaunch_dynamicd", "dynamicd.py")
    info, fds = dyn_mod.exchange_with_fds(socket_path, {"operation": "ssh-attach", "name": name}, expected_fds=3)
    if len(fds) != 3:
        for fd in fds:
            os.close(fd)
        raise RuntimeError("Did not receive TUN and DNS file descriptors from nslaunch-dynamicd")

    tun_fd, dns_udp_fd, dns_tcp_fd = fds
    local_port = int(info["localPort"])
    default_dns = str(info.get("defaultDns", "1.1.1.1"))
    st_path = status_file_path(name)

    state_holder = {
        "host": "",
        "dns": default_dns,
        "state": "Connecting",
        "localPort": local_port,
        "connectedSince": None,
        "lastError": None,
        "reconnectCount": 0,
        "pid": os.getpid(),
    }

    def write_status():
        atomic_write_json(st_path, dict(state_holder))

    def reload_config():
        host, dns = load_sandbox_ssh_config(name, default_dns)
        state_holder["host"] = host
        state_holder["dns"] = dns
        return host, dns

    reload_config()
    write_status()

    # Keep tun_fd inheritable for tun2socks child process
    os.set_inheritable(tun_fd, True)
    tun_proc = subprocess.Popen(
        [
            tun2socks_bin,
            "--device", f"fd://{tun_fd}",
            "--proxy", f"socks5://127.0.0.1:{local_port}",
            "--loglevel", "warn",
            "--mtu", "1500",
        ],
        pass_fds=(tun_fd,),
        stdin=subprocess.DEVNULL,
    )
    os.close(tun_fd)

    dns_udp_sock = socket.socket(fileno=dns_udp_fd)
    dns_udp_sock.setblocking(False)
    dns_tcp_sock = socket.socket(fileno=dns_tcp_fd)
    dns_tcp_sock.setblocking(False)

    loop = asyncio.get_running_loop()
    udp_transport, _ = await loop.create_datagram_endpoint(
        lambda: UdpDnsProtocol(lambda: (local_port, state_holder["dns"])),
        sock=dns_udp_sock,
    )
    tcp_server = await asyncio.start_server(
        lambda r, w: handle_tcp_dns(r, w, lambda: (local_port, state_holder["dns"])),
        sock=dns_tcp_sock,
    )

    stop_event = asyncio.Event()
    reload_event = asyncio.Event()

    def _on_stop():
        stop_event.set()
        reload_event.set()

    def _on_reload():
        reload_event.set()

    loop.add_signal_handler(signal.SIGTERM, _on_stop)
    loop.add_signal_handler(signal.SIGINT, _on_stop)
    loop.add_signal_handler(signal.SIGHUP, _on_reload)

    async def probe_port_ready() -> bool:
        try:
            _r, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", local_port), timeout=0.5)
            w.close()
            await w.wait_closed()
            return True
        except (OSError, asyncio.TimeoutError):
            return False

    backoff_idx = 0
    ssh_proc = None
    try:
        while not stop_event.is_set():
            reload_event.clear()
            try:
                host, _dns = reload_config()
            except Exception as error:
                state_holder["state"] = "Error"
                state_holder["lastError"] = str(error)
                state_holder["connectedSince"] = None
                write_status()
                await reload_event.wait()
                continue

            state_holder["state"] = "Connecting"
            state_holder["connectedSince"] = None
            write_status()

            ssh_proc = await asyncio.create_subprocess_exec(
                ssh_bin,
                "-N",
                "-D", f"127.0.0.1:{local_port}",
                "-o", "ExitOnForwardFailure=yes",
                "-o", "ServerAliveInterval=15",
                "-o", "ServerAliveCountMax=3",
                "-o", "BatchMode=yes",
                "-o", "ConnectTimeout=10",
                "-o", "StrictHostKeyChecking=yes",
                "-o", "ControlMaster=no",
                "-o", "ControlPath=none",
                "--",
                host,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )

            stderr_chunks: list[str] = []

            async def _drain_stderr(proc):
                assert proc.stderr is not None
                while True:
                    line = await proc.stderr.readline()
                    if not line:
                        break
                    text = line.decode(errors="replace").strip()
                    if text:
                        stderr_chunks.append(text)
                        if len(stderr_chunks) > 20:
                            stderr_chunks.pop(0)

            stderr_task = asyncio.create_task(_drain_stderr(ssh_proc))
            wait_task = asyncio.create_task(ssh_proc.wait())
            reload_task = asyncio.create_task(reload_event.wait())
            connected = False

            while not wait_task.done() and not reload_task.done():
                if not connected and await probe_port_ready():
                    connected = True
                    backoff_idx = 0
                    state_holder["state"] = "Connected"
                    state_holder["connectedSince"] = int(time.time())
                    state_holder["lastError"] = None
                    write_status()
                done, _ = await asyncio.wait({wait_task, reload_task}, timeout=0.25 if not connected else 1.0,
                                             return_when=asyncio.FIRST_COMPLETED)
                if done:
                    break
                if tun_proc.poll() is not None:
                    raise RuntimeError(f"tun2socks exited unexpectedly ({tun_proc.returncode})")

            if reload_task.done() and not wait_task.done():
                ssh_proc.terminate()
                try:
                    await asyncio.wait_for(wait_task, timeout=3)
                except asyncio.TimeoutError:
                    ssh_proc.kill()
                    await wait_task
            reload_task.cancel()
            await stderr_task

            if stop_event.is_set():
                break
            if reload_event.is_set():
                backoff_idx = 0
                continue

            new_state, err_msg, should_retry = classify_ssh_error("\n".join(stderr_chunks))
            state_holder["state"] = new_state
            state_holder["lastError"] = err_msg
            state_holder["connectedSince"] = None
            if should_retry:
                state_holder["reconnectCount"] += 1
            write_status()

            if not should_retry:
                # Wait until user triggers SIGHUP (after trusting key / fixing auth) or stops service
                await reload_event.wait()
                backoff_idx = 0
                continue

            delay = BACKOFF_SECONDS[min(backoff_idx, len(BACKOFF_SECONDS) - 1)]
            backoff_idx += 1
            try:
                await asyncio.wait_for(reload_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
    finally:
        if ssh_proc is not None and ssh_proc.returncode is None:
            ssh_proc.terminate()
            try:
                await asyncio.wait_for(ssh_proc.wait(), timeout=3)
            except asyncio.TimeoutError:
                ssh_proc.kill()
        if tun_proc.poll() is None:
            tun_proc.terminate()
            try:
                tun_proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                tun_proc.kill()
        udp_transport.close()
        tcp_server.close()
        try:
            await tcp_server.wait_closed()
        except OSError:
            pass
        state_holder["state"] = "Disconnected"
        state_holder["connectedSince"] = None
        try:
            write_status()
        except OSError:
            pass
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run")
    run_p.add_argument("name")
    run_p.add_argument("--socket", required=True)
    run_p.add_argument("--ssh", required=True)
    run_p.add_argument("--tun2socks", required=True)

    sub.add_parser("hosts")

    insp = sub.add_parser("inspect-host-key")
    insp.add_argument("--ssh", required=True)
    insp.add_argument("--keyscan", required=True)
    insp.add_argument("--keygen", required=True)
    insp.add_argument("host")

    trust = sub.add_parser("trust-host-key")
    trust.add_argument("--ssh", required=True)
    trust.add_argument("--keyscan", required=True)
    trust.add_argument("--keygen", required=True)
    trust.add_argument("host")

    args = parser.parse_args()
    try:
        if args.command == "run":
            return asyncio.run(run_supervisor(args.name, args.socket, args.ssh, args.tun2socks))
        if args.command == "hosts":
            print(json.dumps({"hosts": parse_ssh_config()}))
            return 0
        if args.command == "inspect-host-key":
            print(json.dumps(inspect_host_key(args.ssh, args.keyscan, args.keygen, args.host)))
            return 0
        if args.command == "trust-host-key":
            print(json.dumps(trust_host_key(args.ssh, args.keyscan, args.keygen, args.host)))
            return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(json.dumps({"error": str(error)}))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
