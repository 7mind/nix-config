#!/usr/bin/env python3
"""Specified policy contracts: dummy-backed and controllable-CLI-backed runs."""

from dataclasses import asdict, dataclass
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import ModuleType
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "pkg/nslaunch/netbird-network-policy.py"
TEST_SCRIPT = Path(__file__).resolve()
TEST_TIMEOUT_SECONDS = 30
SECRET_MARKER = "synthetic-sensitive-cli-output"


def load_policy() -> ModuleType:
    spec = importlib.util.spec_from_file_location("netbird_network_policy", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@dataclass(frozen=True)
class Route:
    identifier: str
    selected: bool


@dataclass
class Scene:
    connected: bool
    routes: list[Route]
    effect: str
    failure: str
    raw_status: str | None
    raw_networks: str | None
    history: list[list[str]]


def new_scene() -> Scene:
    return Scene(True, [], "apply", "", None, None, [])


def read_scene(path: Path) -> Scene:
    fields: dict[str, object] = json.loads(path.read_text())
    fields["routes"] = [Route(**route) for route in fields["routes"]]
    return Scene(**fields)


def write_scene(path: Path, scene: Scene) -> None:
    path.write_text(json.dumps(asdict(scene)))


def fake_cli(executable: Path, arguments: list[str]) -> int:
    """Strict, local simulator of the pinned CLI's command/output boundary."""
    state_file = executable.with_suffix(".json")
    scene = read_scene(state_file)
    scene.history.append(arguments)
    operation = arguments[0] if arguments[0] == "status" else arguments[1]
    write_scene(state_file, scene)
    if scene.failure == operation:
        print(SECRET_MARKER)
        print(SECRET_MARKER, file=sys.stderr)
        return 9
    if scene.failure == "timeout":
        import time
        time.sleep(60)
    if arguments == ["status", "--json"]:
        output = scene.raw_status
        if output is None:
            output = json.dumps({"management": {
                "connected": scene.connected, "url": "https://example.invalid", "error": "",
            }})
        print(output)
        return 0
    if arguments == ["networks", "ls"]:
        if scene.raw_networks is not None:
            print(scene.raw_networks)
        elif not scene.routes:
            print("No networks available.")
        else:
            print("Available Networks:")
            for route in scene.routes:
                status = "Selected" if route.selected else "Not Selected"
                print(f"\n  - ID: {route.identifier}\n    Network: 0.0.0.0/0\n    Status: {status}")
        return 0
    if len(arguments) != 3 or arguments[:2] not in (
        ["networks", "select"], ["networks", "deselect"],
    ):
        return 2
    target = arguments[2]
    if scene.effect != "ignore":
        if operation == "select":
            scene.routes = [Route(route.identifier, route.identifier == target) for route in scene.routes]
        elif scene.effect == "clear":
            scene.routes = [Route(route.identifier, False) for route in scene.routes]
        else:
            scene.routes = [Route(route.identifier, route.selected and route.identifier != target)
                            for route in scene.routes]
    if scene.effect == "disconnect":
        scene.connected = False
    write_scene(state_file, scene)
    print("Networks changed successfully.")
    return 0


class FakeCLI:
    def __init__(self, directory: Path, name: str):
        self.executable = directory / name
        self.state_file = self.executable.with_suffix(".json")
        self.executable.write_text(
            f"#!{sys.executable}\nimport runpy, sys\n"
            f"sys.argv = [{str(TEST_SCRIPT)!r}, '--fake-cli', __file__, *sys.argv[1:]]\n"
            f"runpy.run_path({str(TEST_SCRIPT)!r}, run_name='__main__')\n"
        )
        self.executable.chmod(0o755)
        self.write(new_scene())

    def read(self) -> Scene:
        return read_scene(self.state_file)

    def write(self, scene: Scene) -> None:
        write_scene(self.state_file, scene)


class DummyClient:
    def __init__(self, policy: ModuleType):
        self.policy = policy
        self.scene = new_scene()

    def observe(self):
        self.scene.history.append(["status", "--json"])
        if self.scene.failure == "status":
            raise self.policy.PolicyError("status command failed")
        if not self.scene.connected:
            return self.policy.Observation(False, ())
        self.scene.history.append(["networks", "ls"])
        if self.scene.failure == "ls":
            raise self.policy.PolicyError("network listing command failed")
        routes = tuple(self.policy.Network(route.identifier, route.selected) for route in self.scene.routes)
        return self.policy.Observation(True, routes)

    def select(self, identifier: str) -> None:
        self.scene.history.append(["networks", "select", identifier])
        if self.scene.failure == "select":
            raise self.policy.PolicyError("network selection command failed")
        if self.scene.effect != "ignore":
            self.scene.routes = [Route(route.identifier, route.identifier == identifier)
                                 for route in self.scene.routes]
        if self.scene.effect == "disconnect":
            self.scene.connected = False

    def deselect(self, identifier: str) -> None:
        self.scene.history.append(["networks", "deselect", identifier])
        if self.scene.failure == "deselect":
            raise self.policy.PolicyError("network deselection command failed")
        if self.scene.effect == "clear":
            self.scene.routes = [Route(route.identifier, False) for route in self.scene.routes]
        elif self.scene.effect != "ignore":
            self.scene.routes = [Route(route.identifier, route.selected and route.identifier != identifier)
                                 for route in self.scene.routes]
        if self.scene.effect == "disconnect":
            self.scene.connected = False

    def read(self) -> Scene:
        return self.scene

    def write(self, scene: Scene) -> None:
        self.scene = scene


class PolicyContract:
    """Same behavioral contract through both implementations of the client boundary."""

    def setUp(self):
        self.policy = load_policy()
        self.directory = tempfile.TemporaryDirectory(prefix="netbird-policy-")
        self.addCleanup(self.directory.cleanup)
        self.count = 0

    def fixture(self, connected: bool, routes: list[Route]):
        self.count += 1
        if self.use_subprocess:
            fixture = FakeCLI(Path(self.directory.name), f"client-{self.count}")
            fixture.client = self.policy.NetBirdCLI(fixture.executable)
        else:
            fixture = DummyClient(self.policy)
            fixture.client = fixture
        scene = fixture.read()
        scene.connected = connected
        scene.routes = routes
        fixture.write(scene)
        return fixture

    def invoke(self, isolated, ordinary):
        clients = [self.policy.ManagedClient("isolated", isolated.client, True)]
        clients.extend(self.policy.ManagedClient(f"ordinary[{index}]", fixture.client, False)
                       for index, fixture in enumerate(ordinary, 1))
        output = io.StringIO()
        result = self.policy.run_policy("exit", clients, output)
        self.assertNotIn(SECRET_MARKER, output.getvalue())
        return result, output.getvalue()

    def changes(self, fixture):
        return [command for command in fixture.read().history
                if command[:2] in (["networks", "select"], ["networks", "deselect"])]

    def selected(self, fixture):
        return {route.identifier for route in fixture.read().routes if route.selected}

    def test_noop_is_idempotent(self):
        isolated = self.fixture(True, [Route("exit", True), Route("other", False)])
        ordinary = self.fixture(True, [Route("exit", False), Route("other", True)])
        for _ in range(2):
            result, _ = self.invoke(isolated, [ordinary])
            self.assertEqual(result, 0)
        self.assertEqual(self.changes(isolated), [])
        self.assertEqual(self.changes(ordinary), [])
        self.assertEqual(self.selected(ordinary), {"other"})

    def test_isolated_selection_replaces_all_other_selections(self):
        for target_selected in (False, True):
            with self.subTest(target_selected=target_selected):
                isolated = self.fixture(True, [Route("exit", target_selected), Route("other", True)])
                result, output = self.invoke(isolated, [])
                self.assertEqual(result, 0, output)
                self.assertEqual(self.selected(isolated), {"exit"})
                self.assertEqual(self.changes(isolated), [["networks", "select", "exit"]])
                self.assertEqual(isolated.read().history[-2:], [["status", "--json"], ["networks", "ls"]])

    def test_ordinary_deselection_preserves_unrelated_selections(self):
        isolated = self.fixture(True, [Route("exit", True)])
        ordinary = self.fixture(True, [Route("exit", True), Route("other", True), Route("off", False)])
        result, output = self.invoke(isolated, [ordinary])
        self.assertEqual(result, 0, output)
        self.assertEqual(self.selected(ordinary), {"other"})
        self.assertEqual(self.changes(ordinary), [["networks", "deselect", "exit"]])
        self.assertEqual(ordinary.read().history[-2:], [["status", "--json"], ["networks", "ls"]])

    def test_drift_and_restart_are_reconciled_across_invocations(self):
        isolated = self.fixture(True, [Route("exit", False)])
        ordinary = self.fixture(True, [Route("exit", True), Route("other", True)])
        self.assertEqual(self.invoke(isolated, [ordinary])[0], 0)
        scene = isolated.read()
        scene.routes = [Route("exit", False), Route("new", True)]
        isolated.write(scene)
        scene = ordinary.read()
        scene.routes = [Route("exit", True), Route("other", True)]
        ordinary.write(scene)
        self.assertEqual(self.invoke(isolated, [ordinary])[0], 0)
        self.assertEqual(self.selected(isolated), {"exit"})
        self.assertEqual(self.selected(ordinary), {"other"})
        self.assertEqual(len(self.changes(isolated)), 2)
        self.assertEqual(len(self.changes(ordinary)), 2)

    def test_disconnected_is_pending_without_network_commands(self):
        isolated = self.fixture(False, [Route("exit", False)])
        ordinary = self.fixture(True, [Route("exit", True)])
        result, output = self.invoke(isolated, [ordinary])
        self.assertEqual(result, 75, output)
        self.assertIn("pending", output)
        self.assertIn("management disconnected", output)
        self.assertEqual(isolated.read().history, [["status", "--json"]])
        self.assertEqual(self.selected(ordinary), set())
        scene = isolated.read()
        scene.connected = True
        isolated.write(scene)
        self.assertEqual(self.invoke(isolated, [ordinary])[0], 0)
        self.assertEqual(self.selected(isolated), {"exit"})

    def test_disconnected_ordinary_is_pending_and_isolated_still_enforced(self):
        isolated = self.fixture(True, [Route("exit", False)])
        ordinary = self.fixture(False, [Route("exit", True)])
        self.assertEqual(self.invoke(isolated, [ordinary])[0], 75)
        self.assertEqual(self.selected(isolated), {"exit"})
        self.assertEqual(ordinary.read().history, [["status", "--json"]])

    def test_missing_isolated_route_is_pending_but_ordinary_absence_is_noop(self):
        isolated = self.fixture(True, [Route("other", True)])
        ordinary = self.fixture(True, [Route("other", True)])
        result, output = self.invoke(isolated, [ordinary])
        self.assertEqual(result, 75, output)
        self.assertIn("exit network unavailable", output)
        self.assertEqual(self.changes(isolated), [])
        self.assertEqual(self.changes(ordinary), [])
        self.assertEqual(self.selected(ordinary), {"other"})
        isolated = self.fixture(True, [Route("exit", True)])
        self.assertEqual(self.invoke(isolated, [ordinary])[0], 0)

    def test_empty_network_listing_is_pending_only_for_isolated(self):
        isolated = self.fixture(True, [])
        ordinary = self.fixture(True, [])
        self.assertEqual(self.invoke(isolated, [ordinary])[0], 75)
        self.assertEqual(self.changes(isolated), [])
        self.assertEqual(self.changes(ordinary), [])

    def test_successful_command_without_observed_effect_is_error(self):
        isolated = self.fixture(True, [Route("exit", False)])
        scene = isolated.read()
        scene.effect = "ignore"
        isolated.write(scene)
        result, output = self.invoke(isolated, [])
        self.assertEqual(result, 1, output)
        self.assertIn("not observed", output)
        self.assertEqual(self.selected(isolated), set())
        isolated = self.fixture(True, [Route("exit", True)])
        ordinary = self.fixture(True, [Route("exit", True)])
        scene = ordinary.read()
        scene.effect = "ignore"
        ordinary.write(scene)
        self.assertEqual(self.invoke(isolated, [ordinary])[0], 1)

    def test_ordinary_unrelated_selection_loss_is_error(self):
        isolated = self.fixture(True, [Route("exit", True)])
        ordinary = self.fixture(True, [Route("exit", True), Route("other", True)])
        scene = ordinary.read()
        scene.effect = "clear"
        ordinary.write(scene)
        result, output = self.invoke(isolated, [ordinary])
        self.assertEqual(result, 1, output)
        self.assertIn("unrelated selections changed", output)

    def test_management_disconnect_during_command_is_pending_not_converged(self):
        isolated = self.fixture(True, [Route("exit", False)])
        scene = isolated.read()
        scene.effect = "disconnect"
        isolated.write(scene)
        result, output = self.invoke(isolated, [])
        self.assertEqual(result, 75, output)
        self.assertIn("pending", output)
        self.assertEqual(isolated.read().history[-1], ["status", "--json"])

    def test_cli_failures_are_errors_and_clients_are_independent(self):
        for operation in ("status", "ls", "select", "deselect"):
            with self.subTest(operation=operation):
                isolated = self.fixture(True, [Route("exit", operation == "deselect")])
                ordinary = self.fixture(True, [Route("exit", True)])
                failing = ordinary if operation == "deselect" else isolated
                scene = failing.read()
                scene.failure = operation
                failing.write(scene)
                result, output = self.invoke(isolated, [ordinary])
                self.assertEqual(result, 1, output)
                self.assertIn("error", output)
                if operation != "deselect":
                    self.assertEqual(self.selected(ordinary), set())

    def test_multiple_ordinary_clients_continue_after_failure_and_pending(self):
        isolated = self.fixture(False, [])
        failed = self.fixture(True, [Route("exit", True)])
        scene = failed.read()
        scene.failure = "ls"
        failed.write(scene)
        ordinary = self.fixture(True, [Route("exit", True), Route("other", True)])
        result, output = self.invoke(isolated, [failed, ordinary])
        self.assertEqual(result, 1, output)
        self.assertIn("ordinary[2]", output)
        self.assertEqual(self.selected(ordinary), {"other"})


class DummyPolicyTests(PolicyContract, unittest.TestCase):
    use_subprocess = False


class SubprocessPolicyTests(PolicyContract, unittest.TestCase):
    use_subprocess = True


class EntryPointTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="netbird-policy-cli-")
        self.addCleanup(self.directory.cleanup)
        self.isolated = FakeCLI(Path(self.directory.name), "isolated")
        self.ordinary = FakeCLI(Path(self.directory.name), "ordinary")

    def invoke(self, arguments: list[str]):
        return subprocess.run([sys.executable, str(SCRIPT), *arguments],
                              capture_output=True, text=True, timeout=TEST_TIMEOUT_SECONDS)

    def test_cli_enforces_declared_selection_and_exclusion(self):
        for fixture in (self.isolated, self.ordinary):
            scene = fixture.read()
            scene.routes = [Route("exit", fixture is self.ordinary), Route("other", True)]
            fixture.write(scene)
        result = self.invoke(["--exit-network", "exit", "--isolated-client", str(self.isolated.executable),
                              "--ordinary-client", str(self.ordinary.executable)])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual({route.identifier for route in self.isolated.read().routes if route.selected}, {"exit"})
        self.assertEqual({route.identifier for route in self.ordinary.read().routes if route.selected}, {"other"})
        self.assertIn("isolated", result.stdout)
        self.assertIn("ordinary[1]", result.stdout)
        self.assertEqual(result.stderr, "")

    def test_cli_pending_exit_status_and_repeatable_ordinary_option(self):
        second = FakeCLI(Path(self.directory.name), "ordinary-2")
        for fixture in (self.ordinary, second):
            scene = fixture.read()
            scene.routes = [Route("exit", True)]
            fixture.write(scene)
        result = self.invoke(["--exit-network", "exit", "--isolated-client", str(self.isolated.executable),
                              "--ordinary-client", str(self.ordinary.executable),
                              "--ordinary-client", str(second.executable)])
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assertTrue(all(not fixture.read().routes[0].selected for fixture in (self.ordinary, second)))

    def test_cli_errors_do_not_emit_subprocess_output(self):
        scene = self.isolated.read()
        scene.failure = "status"
        self.isolated.write(scene)
        result = self.invoke(["--exit-network", "exit", "--isolated-client", str(self.isolated.executable)])
        self.assertEqual(result.returncode, 1)
        self.assertIn("isolated: error: status command failed", result.stdout)
        self.assertNotIn(SECRET_MARKER, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")

    def test_cli_rejects_relative_paths_reserved_id_and_conflicting_clients(self):
        for target, isolated, ordinary in (
            ("exit", "relative", str(self.ordinary.executable)),
            ("exit", str(self.isolated.executable), "relative"),
            ("all", str(self.isolated.executable), str(self.ordinary.executable)),
            ("", str(self.isolated.executable), str(self.ordinary.executable)),
            ("exit", str(self.isolated.executable), str(self.isolated.executable)),
        ):
            with self.subTest(target=target, isolated=isolated, ordinary=ordinary):
                result = self.invoke(["--exit-network", target, "--isolated-client", isolated,
                                      "--ordinary-client", ordinary])
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.isolated.read().history, [])
                self.assertEqual(self.ordinary.read().history, [])


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.policy = load_policy()
        self.directory = tempfile.TemporaryDirectory(prefix="netbird-policy-protocol-")
        self.addCleanup(self.directory.cleanup)
        self.fixture = FakeCLI(Path(self.directory.name), "client")
        self.client = self.policy.NetBirdCLI(self.fixture.executable)

    def test_malformed_status_is_error_not_disconnected(self):
        for output in (
            "not-json", "null", "[]", "{}", '{"management":null}',
            '{"management":{"connected":"false","url":"","error":""}}',
            '{"management":{"connected":0,"url":"","error":""}}',
            '{"management":{"connected":false,"url":7,"error":""}}',
            '{"management":{"connected":false,"url":"","error":false}}',
            '{"management":{"connected":false,"url":""}}',
            '{"management":{"connected":true,"connected":false,"url":"","error":""}}',
        ):
            with self.subTest(output=output):
                scene = self.fixture.read()
                scene.raw_status = output
                self.fixture.write(scene)
                with self.assertRaises(self.policy.PolicyError):
                    self.client.observe()

    def test_nonstandard_json_constants_are_rejected(self):
        for constant in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(constant=constant):
                scene = self.fixture.read()
                scene.raw_status = ('{"management":{"connected":true,"url":"","error":""},'
                                    f'"unexpected":{constant}' + '}')
                self.fixture.write(scene)
                with self.assertRaises(self.policy.PolicyError):
                    self.client.observe()

    def test_malformed_or_duplicate_networks_fail_closed(self):
        valid = "  - ID: exit\n    Network: 0.0.0.0/0\n    Status: Selected"
        for output in (
            "", "Available Networks:", "unexpected", "No networks available.\nextra",
            "Available Networks:\n\n    Status: Selected",
            "Available Networks:\n\n" + valid.replace("exit", ""),
            "Available Networks:\n\n" + valid.replace("Status: Selected", "Status: unknown"),
            "Available Networks:\n\n" + valid.replace("    Status: Selected", ""),
            "Available Networks:\n\n" + valid + "\n    Status: Not Selected",
            "Available Networks:\n\n" + valid + "\n\n" + valid,
            "Available Networks:\n\n" + valid.replace("Network: 0.0.0.0/0", "Unsupported: value"),
            "Available Networks:\n\n" + valid.replace("Network: 0.0.0.0/0", "Domains: example.invalid"),
        ):
            with self.subTest(output=output):
                scene = self.fixture.read()
                scene.raw_networks = output
                self.fixture.write(scene)
                with self.assertRaises(self.policy.PolicyError):
                    self.client.observe()

    def test_domain_routes_and_resolved_ip_details_are_supported(self):
        scene = self.fixture.read()
        scene.raw_networks = (
            "Available Networks:\n\n"
            "  - ID: exit\n    Network: 0.0.0.0/0\n    Status: Selected\n\n"
            "  - ID: domain\n    Domains: *.example.invalid\n    Status: Not Selected\n"
            "    Resolved IPs:\n      [one.example.invalid]: 192.0.2.1, 192.0.2.2\n\n"
            "  - ID: unresolved\n    Domains: other.invalid\n    Status: Selected\n    Resolved IPs: -\n"
        )
        self.fixture.write(scene)
        observed = self.client.observe()
        self.assertEqual(observed.networks, (
            self.policy.Network("exit", True), self.policy.Network("domain", False),
            self.policy.Network("unresolved", True),
        ))

    def test_subprocess_timeout_and_exec_failure_are_sanitized_errors(self):
        scene = self.fixture.read()
        scene.failure = "timeout"
        self.fixture.write(scene)
        original_timeout = self.policy.COMMAND_TIMEOUT_SECONDS
        self.policy.COMMAND_TIMEOUT_SECONDS = 0.1
        self.addCleanup(setattr, self.policy, "COMMAND_TIMEOUT_SECONDS", original_timeout)
        with self.assertRaises(self.policy.PolicyError) as error:
            self.client.observe()
        self.assertIn("timed out", str(error.exception))
        self.assertNotIn(SECRET_MARKER, str(error.exception))
        missing = self.policy.NetBirdCLI(Path(self.directory.name) / "absent")
        with self.assertRaises(self.policy.PolicyError):
            missing.observe()

    def test_invalid_utf8_is_protocol_error(self):
        self.fixture.executable.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.buffer.write(b'\\xff')\n")
        with self.assertRaises(self.policy.PolicyError):
            self.client.observe()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--fake-cli":
        sys.exit(fake_cli(Path(sys.argv[2]), sys.argv[3:]))
    unittest.main()
