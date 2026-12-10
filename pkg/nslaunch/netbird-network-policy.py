#!/usr/bin/env python3
"""Reconcile NetBird 0.81.5 network selections once; a timer owns retries."""

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import NoReturn, Protocol, Sequence, TextIO


COMMAND_TIMEOUT_SECONDS = 10
PENDING_EXIT_STATUS = 75
RESOLVED_IP_LINE = re.compile(r"      \[[^\]\r\n]+\]: \S.*")


class PolicyError(Exception):
    """A sanitized CLI, protocol, or observed-postcondition failure."""


@dataclass(frozen=True)
class Network:
    identifier: str
    selected: bool


@dataclass(frozen=True)
class Observation:
    connected: bool
    networks: tuple[Network, ...]


class Client(Protocol):
    def observe(self) -> Observation: ...
    def select(self, identifier: str) -> None: ...
    def deselect(self, identifier: str) -> None: ...


@dataclass(frozen=True)
class ManagedClient:
    label: str
    client: Client
    isolated: bool


def unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise PolicyError("invalid status JSON: duplicate field")
        result[key] = value
    return result


def invalid_json_constant(_constant: str) -> NoReturn:
    raise PolicyError("invalid status JSON: nonstandard constant")


def management_connected(output: str) -> bool:
    try:
        document: object = json.loads(output, object_pairs_hook=unique_json_object,
                                      parse_constant=invalid_json_constant)
    except (ValueError, RecursionError) as error:
        raise PolicyError("invalid status JSON") from error
    if not isinstance(document, dict):
        raise PolicyError("invalid status JSON: expected object")
    management = document.get("management")
    if not isinstance(management, dict):
        raise PolicyError("invalid status JSON: missing management object")
    connected = management.get("connected")
    if (not isinstance(connected, bool)
            or not isinstance(management.get("url"), str)
            or not isinstance(management.get("error"), str)):
        raise PolicyError("invalid status JSON: management field types")
    return connected


def parse_networks(output: str) -> tuple[Network, ...]:
    text = output.strip()
    if text == "No networks available.":
        return ()
    blocks = text.split("\n\n")
    if blocks[0] != "Available Networks:" or len(blocks) == 1:
        raise PolicyError("invalid network listing: expected network blocks")
    networks: list[Network] = []
    identifiers: set[str] = set()
    for block in blocks[1:]:
        lines = block.splitlines()
        if len(lines) < 3 or not lines[0].startswith("  - ID: "):
            raise PolicyError("invalid network listing: malformed network block")
        identifier = lines[0].removeprefix("  - ID: ")
        if (not identifier or identifier != identifier.strip()
                or any(ord(character) < 32 or ord(character) == 127 for character in identifier)):
            raise PolicyError("invalid network listing: malformed network ID")
        if identifier in identifiers:
            raise PolicyError("invalid network listing: duplicate network ID")
        identifiers.add(identifier)
        if lines[2] not in ("    Status: Selected", "    Status: Not Selected"):
            raise PolicyError("invalid network listing: missing or malformed selection status")
        if lines[1].startswith("    Network: ") and lines[1].removeprefix("    Network: ").strip():
            valid_details = len(lines) == 3
        elif lines[1].startswith("    Domains: ") and lines[1].removeprefix("    Domains: ").strip():
            valid_details = (
                (len(lines) == 4 and lines[3] == "    Resolved IPs: -")
                or (len(lines) > 4 and lines[3] == "    Resolved IPs:"
                    and all(RESOLVED_IP_LINE.fullmatch(line) for line in lines[4:]))
            )
        else:
            valid_details = False
        if not valid_details:
            raise PolicyError("invalid network listing: malformed network details")
        networks.append(Network(identifier, lines[2] == "    Status: Selected"))
    return tuple(networks)


class NetBirdCLI:
    def __init__(self, executable: Path):
        self.executable = executable

    def run(self, arguments: list[str], operation: str) -> str:
        try:
            result = subprocess.run(
                [str(self.executable), *arguments], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                timeout=COMMAND_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as error:
            raise PolicyError(f"{operation} command timed out") from error
        except (OSError, UnicodeError) as error:
            raise PolicyError(f"{operation} command could not be read or executed") from error
        if result.returncode != 0:
            raise PolicyError(f"{operation} command failed (exit {result.returncode})")
        return result.stdout

    def observe(self) -> Observation:
        connected = management_connected(self.run(["status", "--json"], "status"))
        if not connected:
            return Observation(False, ())
        return Observation(True, parse_networks(self.run(["networks", "ls"], "network listing")))

    def select(self, identifier: str) -> None:
        # The pinned CLI's default is replace; never use --append here.
        self.run(["networks", "select", identifier], "network selection")

    def deselect(self, identifier: str) -> None:
        self.run(["networks", "deselect", identifier], "network deselection")


def connected_observation(managed: ManagedClient, output: TextIO) -> Observation | None:
    observed = managed.client.observe()
    if not observed.connected:
        print(f"{managed.label}: pending: management disconnected; policy deferred", file=output)
        return None
    return observed


def selected_networks(observed: Observation) -> frozenset[str]:
    return frozenset(network.identifier for network in observed.networks if network.selected)


def reconcile(exit_network: str, managed: ManagedClient, output: TextIO) -> int:
    before = connected_observation(managed, output)
    if before is None:
        return PENDING_EXIT_STATUS
    selected_before = selected_networks(before)
    available = any(network.identifier == exit_network for network in before.networks)
    if managed.isolated:
        if not available:
            print(f"{managed.label}: pending: exit network unavailable", file=output)
            return PENDING_EXIT_STATUS
        if selected_before != {exit_network}:
            print(f"{managed.label}: requesting exit-only network selection (replace)", file=output)
            managed.client.select(exit_network)
            after = connected_observation(managed, output)
            if after is None:
                return PENDING_EXIT_STATUS
            if selected_networks(after) != {exit_network}:
                raise PolicyError("exit-only selection not observed after command")
        print(f"{managed.label}: converged: exit-only network selection observed", file=output)
    else:
        if exit_network in selected_before:
            print(f"{managed.label}: requesting exit network deselection", file=output)
            managed.client.deselect(exit_network)
            after = connected_observation(managed, output)
            if after is None:
                return PENDING_EXIT_STATUS
            selected_after = selected_networks(after)
            if exit_network in selected_after:
                raise PolicyError("exit exclusion not observed after command")
            if selected_after != selected_before - {exit_network}:
                raise PolicyError("unrelated selections changed after deselection")
        detail = "not selected" if available else "unavailable; no action"
        print(f"{managed.label}: converged: exit network {detail}", file=output)
    return 0


def run_policy(exit_network: str, clients: Sequence[ManagedClient], output: TextIO) -> int:
    failed = False
    pending = False
    for managed in clients:
        try:
            result = reconcile(exit_network, managed, output)
            pending = pending or result == PENDING_EXIT_STATUS
        except PolicyError as error:
            print(f"{managed.label}: error: {error}", file=output)
            failed = True
    if failed:
        return 1
    return PENDING_EXIT_STATUS if pending else 0


def absolute_cli(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise argparse.ArgumentTypeError("client executable must be an absolute path")
    return path


def network_id(value: str) -> str:
    if (not value or value == "all" or value.startswith("-") or value != value.strip()
            or any(ord(character) < 32 or ord(character) == 127 for character in value)):
        raise argparse.ArgumentTypeError("exit network must be a nonempty, non-reserved network ID")
    return value


def main(arguments: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exit-network", required=True, type=network_id)
    parser.add_argument("--isolated-client", required=True, type=absolute_cli)
    parser.add_argument("--ordinary-client", action="append", type=absolute_cli, default=[])
    options = parser.parse_args(arguments)
    paths = [options.isolated_client, *options.ordinary_client]
    if len(set(paths)) != len(paths):
        parser.error("each client executable must be distinct")
    clients = [ManagedClient("isolated", NetBirdCLI(options.isolated_client), True)]
    clients.extend(ManagedClient(f"ordinary[{index}]", NetBirdCLI(path), False)
                   for index, path in enumerate(options.ordinary_client, 1))
    return run_policy(options.exit_network, clients, sys.stdout)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
