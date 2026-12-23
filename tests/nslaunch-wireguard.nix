{ pkgs }:

let
  # Test-only WireGuard keys, never used outside the VM.
  client = {
    private = "qHtVYdqnMXIejokV/Lw0FasWvR71gicY5PI7olFsXkU=";
    public = "JdJP+08JrHAxKKwzzS6OjITmX1OfiWt4jsd6JUfmnls=";
  };
  first = {
    private = "0B8qRsgwzxKZn2IRkizPzdD7Se0dWe4Obn+0rT1UHk4=";
    public = "IB78CifYS1Q1KQOjV1BfvPObTZvJNSW/RbRU5bforg8=";
    transport = "192.0.2";
  };
  second = {
    private = "gIfmCFDO+aCcGSBIvxFheoOtb/CKRFpL86b+zvH+Zng=";
    public = "GKpMi59vnc237yzPk+wnVzOJgbsF0oKk+wVk8Hw9TXo=";
    transport = "198.51.100";
  };
  curl = "${pkgs.curl}/bin/curl --noproxy '*' -fsS --max-time 2";
  controller = pkgs.lib.fileset.toSource {
    root = ../pkg/nslaunch;
    fileset = pkgs.lib.fileset.unions [ ../pkg/nslaunch/wireguard-control.py ../pkg/nslaunch/wireguard_desktop.py ];
  };
  checkedSwitch = pkgs.writeText "checked-wireguard-switch.py" ''
    import base64
    import importlib.util
    import json
    import os
    import sys
    import tempfile
    import threading
    from pathlib import Path

    sys.path[:0] = ["${controller}", "${../pkg/nordvpn-wireguard-extractor}"]
    spec = importlib.util.spec_from_file_location("control", "${controller}/wireguard-control.py")
    control = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = control
    spec.loader.exec_module(control)
    from nordvpn_wireguard_extractor import ConnectivityResult, EndpointCandidate, WireGuardConnectivityChecker, WireGuardPeer
    from wireguard_desktop import arguments

    def test_key(number):
        return base64.b64encode(bytes([number]) * 32).decode()

    class Unreachable:
        def __init__(self):
            self.endpoints = []
            self.keys = []
            self.lock = threading.Lock()
            self.overlap = threading.Barrier(control.SEARCH_JOBS)

        def check(self, peer):
            with self.lock:
                self.endpoints.append(peer.endpoint)
                self.keys.append(peer.public_key)
            self.overlap.wait(timeout=3)
            return ConnectivityResult(False, "no WireGuard handshake")

    with tempfile.TemporaryDirectory() as work:
        settings = Path(work) / "profile.json"
        settings.write_text(json.dumps({
            "namespace": "wg-work", "interface": "wg-1", "privateKeyFile": "/etc/wg-fixture/client",
            "stateDirectory": "/var/lib/nslaunch-wg-work", "runtimeDirectory": "/run/nslaunch-wg-work",
            "address": "10.77.0.2/32", "dns": "10.77.0.1", "peerPublicKey": "${first.public}",
            "peerEndpoints": ["${first.transport}.2:51820"], "nordvpn": True,
        }))
        try:
            with Path("/etc/wg-fixture/client").open("rb"):
                pass
        except PermissionError:
            pass
        else:
            raise AssertionError("The confined service can read the original user-owned key")
        credential = Path(os.environ["CREDENTIALS_DIRECTORY"], sys.argv[1])
        tunnel = control.Tunnel(settings, key_file=credential)
        selection = control.Selection(control.Peer("${second.transport}.2:51820", "${second.public}"),
                                      "nl102.nordvpn.com")
        with tunnel.locked(wait=False):
            before = tunnel.current()
            try:
                tunnel.switch(selection, verify=lambda peer: tunnel.verify_exit(peer, "http://10.77.0.1:8081/"))
            except ValueError as failure:
                assert "handshook, but the tunnel HTTPS check failed. Previous peer restored." in str(failure), failure
            else:
                raise AssertionError("Unchecked peer was accepted")
            assert tunnel.current() == before and tunnel.selected() is None
            tunnel.resolver = "10.77.0.3"
            try:
                tunnel.switch(selection, verify=lambda peer: tunnel.verify_quality(peer, "http://10.77.0.1:8080/"))
            except control.ExitVerificationFailed as failure:
                assert "DNS check failed through resolver 10.77.0.3. Previous peer restored." in str(failure), failure
            else:
                raise AssertionError("Peer with failed DNS was accepted")
            assert tunnel.current() == before and tunnel.selected() is None
            tunnel.resolver = "10.77.0.1"

            def verify(peer):
                tunnel.verify_quality(peer, "http://10.77.0.1:8080/")

            dummy = Unreachable()
            tunnel.key_file = Path("/etc/wg-fixture/second")
            try:
                tunnel.select_working({selection.hostname: selection.peer}, dummy, verify, print)
            except ValueError as failure:
                assert "key does not match the running interface" in str(failure), failure
            else:
                raise AssertionError("Search ran with a different client key")
            assert not dummy.endpoints and tunnel.current() == before
            tunnel.key_file = credential
            candidates = {
                "nl99.nordvpn.com": control.Peer("192.0.2.10:51820", test_key(10)),
                "nl98.nordvpn.com": control.Peer("198.51.100.240:51820", test_key(10)),
                "nl97.nordvpn.com": control.Peer("198.51.100.241:51820", before.public_key),
            }
            candidates.update({f"nl{number}.nordvpn.com": control.Peer(f"192.0.2.{number}:51820", test_key(number + 1))
                               for number in range(10, 25)})
            candidates["nl100.nordvpn.com"] = control.Peer("198.51.100.10:51820", test_key(98))
            candidates["nl101.nordvpn.com"] = control.Peer("203.0.113.10:51820", test_key(99))
            attempts = []
            try:
                tunnel.select_working(candidates, dummy, verify, attempts.append)
            except ValueError as failure:
                assert f"checking {control.SEARCH_LIMIT} alternate endpoints; selection unchanged" in str(failure), failure
            else:
                raise AssertionError("Unreachable catalogue succeeded")
            assert len(dummy.endpoints) == len(set(dummy.endpoints)) == control.SEARCH_LIMIT
            assert len(dummy.keys) == len(set(dummy.keys)) == control.SEARCH_LIMIT
            assert before.public_key not in dummy.keys
            assert [line.split()[1].removesuffix(":") for line in attempts[:3]] == [
                "192.0.2.10:51820", "198.51.100.10:51820", "203.0.113.10:51820",
            ], attempts
            assert tunnel.current() == before and tunnel.selected() is None

        class Catalogue:
            def discover_peers(self, country):
                assert country == "nl", country
                return [EndpointCandidate("nl101.nordvpn.com", WireGuardPeer("${second.transport}.2:51821", test_key(143))),
                        EndpointCandidate(selection.hostname, WireGuardPeer(selection.peer.endpoint, selection.peer.public_key))]

        WireGuardConnectivityChecker.PROBE_URL = "http://10.77.0.1:8080/probe"
        request = arguments({"operation": "select-working-exit", "country": "nl"})
        reply = control.desktop_operation(tunnel, Catalogue(), *request)
        assert "selected after WireGuard, HTTPS and DNS checks" in reply["message"], reply
        assert reply["status"]["selection"] == selection.to_record() and reply["status"]["lastHandshakeUnix"] > 0, reply
        assert tunnel.selected() == selection and tunnel.current() == selection.peer
        assert "already active" in control.desktop_operation(tunnel, Catalogue(), *request)["message"]
  '';
  probe = pkgs.writeShellScriptBin "slack" ''
    set -eu
    ${pkgs.gnugrep}/bin/grep -Fx workspace-marker "$XDG_CONFIG_HOME/Slack/Preferences"
    if [[ ''${1:-} == appearance ]]; then
      printf 'theme=%s\n' "$GTK_THEME"
      test -d "$GIO_EXTRA_MODULES"
      test -f "$GSETTINGS_SCHEMA_DIR/gschemas.compiled"
      dconf read /org/gnome/desktop/wm/preferences/button-layout
    fi
    if [[ ''${1:-} == watch ]]; then
      echo "$$" >"$HOME/watcher"
      while :; do
        if response=$(${curl} http://exit.test:8080/ 2>/dev/null); then
          echo "$response" >>"$HOME/exits"
        fi
        sleep 1
      done
    fi
  '';
  serve = pkgs.writeText "wireguard-test-http.py" ''
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import sys

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ip=192.0.2.10\n" if self.path == "/probe" else sys.argv[1].encode())

    HTTPServer((sys.argv[2], 8080), Handler).serve_forever()
  '';
  setupPeer = name: peer: pkgs.writeShellScript "nslaunch-peer-${name}" ''
    set -euo pipefail
    export PATH=${pkgs.lib.makeBinPath [ pkgs.iproute2 pkgs.wireguard-tools ]}
    ip netns add ${name}
    ip link add peer-${name} type veth peer name underlay netns ${name}
    ip addr add ${peer.transport}.1/24 dev peer-${name}
    ip link set peer-${name} up
    ip -n ${name} addr add ${peer.transport}.2/24 dev underlay
    ip -n ${name} link set underlay up
    ip -n ${name} link set lo up
    ip -n ${name} link add exit type wireguard
    ip netns exec ${name} wg set exit listen-port 51820 private-key /etc/wg-fixture/${name} \
      peer ${client.public} allowed-ips 10.77.0.2/32
    ip -n ${name} addr add 10.77.0.1/24 dev exit
    ip -n ${name} link set exit up
    ip netns exec ${name} ${pkgs.dnsmasq}/bin/dnsmasq --no-resolv --bind-interfaces \
      --listen-address=10.77.0.1 --address=/exit.test/10.77.0.1 \
      --address=/one.one.one.one/1.1.1.1 --pid-file=/run/${name}-dns.pid
    ip netns exec ${name} ${pkgs.python3}/bin/python3 ${serve} ${name} 10.77.0.1
  '';
in
pkgs.testers.runNixOSTest {
  name = "nslaunch-wireguard";
  requiredFeatures.kvm = false;
  qemu.forceAccel = false;

  nodes.machine = { ... }: {
    imports = [ ../modules/nixos/nslaunch.nix ];
    users.users.browser.isNormalUser = true;
    smind.nslaunch.profiles.work = {
      user = "browser";
      slot = 1;
      trayColor = "#3584E4";
      wg = {
        privateKeyFile = "/etc/wg-fixture/client";
        address = "10.77.0.2/32";
        dns = "10.77.0.1";
        peerPublicKey = first.public;
        peerEndpoints = [ "${first.transport}.2:51820" ];
        nordvpn = true;
      };
      apps.slack = {
        package = probe;
        name = "Slack Probe";
        icon = "utilities-terminal";
        gnomeAppearance = true;
        gnomeReopenHidden = true;
        mimeTypes = [ "x-scheme-handler/slack" ];
        legacyConfigDir = "Slack";
      };
    };
    networking.dhcpcd.denyInterfaces = [ "peer-first" "peer-second" ];
    environment.etc."wg-fixture/client" = { text = client.private; user = "browser"; mode = "0400"; };
    environment.etc."wg-fixture/first" = { text = first.private; mode = "0400"; };
    environment.etc."wg-fixture/second" = { text = second.private; mode = "0400"; };
    environment.systemPackages = [ pkgs.curl pkgs.dnsutils pkgs.iproute2 pkgs.wireguard-tools ];
  };

  # Behavioral-Active Effectual Good-Communication: kernel WireGuard and controlled peers.
  testScript = { nodes, ... }:
    let
      inherit (pkgs.lib) concatStringsSep escapeShellArg;
      serviceConfig = nodes.machine.systemd.services."nslaunch-control-wg-work@".serviceConfig;
      credential = builtins.head serviceConfig.LoadCredential;
      credentialName = builtins.head (pkgs.lib.splitString ":" credential);
    in ''
    import json

    machine.start()
    machine.wait_for_unit("nslaunch-wg-work.service")
    machine.wait_for_unit("multi-user.target")

    # Failed startup must not clean up a namespace that the service did not create.
    machine.succeed("systemctl stop nslaunch-wg-work.service; ip netns add wg-work")
    other_namespace = machine.succeed("stat -Lc %i /run/netns/wg-work")
    machine.fail("systemctl start nslaunch-wg-work.service")
    assert machine.succeed("stat -Lc %i /run/netns/wg-work") == other_namespace
    machine.succeed("ip netns del wg-work; systemctl start nslaunch-wg-work.service")
    prepared = "runuser -u browser -- env XDG_RUNTIME_DIR=/run/probe-runtime "
    launch = prepared + "nslaunch wg work "
    path = "/home/browser/.local/share/nslaunch/profiles/work/home"
    url = "http://exit.test:8080/"
    curl = "${curl} "

    def host_routes():
        records = [json.loads(machine.succeed("ip -j " + command))
                   for command in ("-4 route show", "-4 rule show", "-6 route show")]
        for table in records:
            for entry in table:
                entry.pop("expires", None)
        return records

    machine.succeed("install -d -o browser -g users -m 0700 /run/probe-runtime")
    machine.succeed("systemd-run --unit=first-exit ${setupPeer "first" first}")
    machine.succeed("systemd-run --unit=second-exit ${setupPeer "second" second}")
    machine.wait_until_succeeds("test -s /run/first-dns.pid && test -s /run/second-dns.pid")
    machine.wait_until_succeeds(launch + curl + url + " | grep -Fx first")
    before_host_routes = host_routes()
    namespace = machine.succeed("stat -Lc %i /run/netns/wg-work").strip()
    links = json.loads(machine.succeed("ip -n wg-work -d -j link"))
    assert {link["ifname"] for link in links} == {"lo", "id0", "wg-1"}, links
    id0 = next(link for link in links if link["ifname"] == "id0")
    assert id0["linkinfo"]["info_kind"] == "dummy" and id0["address"].startswith("02:"), id0
    assert json.loads(machine.succeed("ip -n wg-work -j addr show dev id0"))[0]["addr_info"] == []
    machine.fail("ip link show wg-1")
    machine.fail("runuser -u nobody -- nslaunch wg work true")
    machine.fail("runuser -u browser -- nsmaint wg work apply-exit")
    read = "runuser -u browser -- nsmaint wg work desktop "
    assert json.loads(machine.succeed(read + "status"))["status"]["lastHandshakeUnix"] > 0
    machine.fail("runuser -u nobody -- nsmaint wg work desktop status")
    machine.fail("nsmaint wg work desktop status")
    machine.fail(read + "select-peer public-key 192.0.2.1:51820")
    machine.fail(read + "exits 'invalid code'")
    code, output = machine.execute("nsmaint wg work select-working-exit 'invalid code' 2>&1")
    assert code != 0 and "Expected a two-letter NordVPN country code" in output, output
    machine.succeed("grep -Eq '^Exec=.* wg work slack %U$' /run/current-system/sw/share/applications/nslaunch-wg-work-slack.desktop")
    machine.succeed("grep -Eq '^MimeType=x-scheme-handler/slack;?$' /run/current-system/sw/share/applications/nslaunch-wg-work-slack.desktop")

    old = "/home/browser/.config/Slack"
    machine.succeed(f"runuser -u browser -- sh -c 'mkdir -p {old}; echo workspace-marker >{old}/Preferences'")
    code, output = machine.execute(launch + "slack check 2>&1")
    assert code != 0 and "nsmaint migrate-app work slack" in output, output
    machine.fail("nsmaint migrate-app work slack")
    machine.succeed(prepared + "nsmaint migrate-app work slack")
    machine.fail(prepared + "nsmaint migrate-app work slack")
    machine.succeed(f"cmp {old}/Preferences {path}/.config/Slack/Preferences")
    machine.succeed(launch + "slack check | grep -Fx workspace-marker")

    gnome = prepared + "XDG_CURRENT_DESKTOP=GNOME GSETTINGS_BACKEND=keyfile GTK_THEME=HostOnly "
    gsettings = "${pkgs.glib.bin}/bin/gsettings --schemadir ${pkgs.glib.makeSchemaPath pkgs.gsettings-desktop-schemas "gsettings-desktop-schemas-${pkgs.gsettings-desktop-schemas.version}"} set "
    layout = "close,minimize,maximize:"
    machine.succeed(gnome + gsettings + "org.gnome.desktop.interface color-scheme prefer-dark")
    machine.succeed(gnome + gsettings + "org.gnome.desktop.wm.preferences button-layout " + layout)
    observed = machine.succeed(gnome + "nslaunch wg work slack appearance").splitlines()
    assert observed == ["workspace-marker", "theme=Adwaita:dark", f"'{layout}'"], observed

    machine.succeed("systemd-run --unit=running-app --setenv=PATH=/run/current-system/sw/bin " + launch + "slack watch")
    machine.wait_until_succeeds(f"grep -Fx first {path}/exits")
    watcher = machine.succeed(f"head -1 {path}/watcher")
    app_main_pid = machine.succeed("systemctl show -p MainPID --value running-app.service")
    assert int(app_main_pid) > 0
    cgroup = machine.succeed("systemctl show -p ControlGroup --value running-app.service").strip()
    pids = machine.succeed(f"cat /sys/fs/cgroup{cgroup}/cgroup.procs").split()
    slack_pid = next(pid for pid in pids if machine.succeed(f"cat /proc/{pid}/comm").strip() == "slack")
    restore = json.loads(machine.succeed(prepared + f"nsmaint desktop-restorable 1 {slack_pid}"))
    assert restore == [{"pid": int(slack_pid), "profile": "work", "backend": "wg", "appId": "slack",
                        "app": "Slack Probe", "icon": "utilities-terminal"}], restore
    observed = json.loads(machine.succeed(prepared + f"nsmaint desktop-restore-state {slack_pid}"))
    hidden = json.loads(machine.succeed(prepared + "nsmaint desktop-restore-state"))
    assert hidden["windows"] == [] and hidden["running"] == observed["running"], hidden
    app_state, = hidden["running"]
    assert app_state["reopenHidden"] and app_state["instance"] == observed["windows"][0]["instance"], observed
    assert app_state["showWhileVisible"] and observed["windows"][0]["showWhileVisible"], observed
    assert app_state["trayColor"] == observed["windows"][0]["trayColor"] == "#3584E4", observed
    confinement = " -p ProtectSystem=strict -p ProtectHome=true -p PrivateTmp=true -p NoNewPrivileges=true"
    confinement += " -p ${escapeShellArg "CapabilityBoundingSet=${concatStringsSep " " serviceConfig.CapabilityBoundingSet}"}"
    confinement += " -p ${escapeShellArg "ReadWritePaths=${concatStringsSep " " serviceConfig.ReadWritePaths}"}"
    confinement += " -p ${escapeShellArg "LoadCredential=${credential}"}"
    tools = " --setenv=PATH=${pkgs.lib.makeBinPath [ pkgs.iproute2 pkgs.wireguard-tools pkgs.curl pkgs.dnsutils ]}"
    machine.succeed("systemd-run --wait --pipe --collect" + confinement + tools + " ${pkgs.python3}/bin/python3 ${checkedSwitch} ${escapeShellArg credentialName}")
    machine.fail("ip netns list | grep -q '^nordcheck-'")
    machine.wait_until_succeeds(f"grep -Fx second {path}/exits")
    assert machine.succeed(f"head -1 {path}/watcher") == watcher
    assert machine.succeed("systemctl show -p MainPID --value running-app.service") == app_main_pid
    assert machine.succeed("stat -Lc %i /run/netns/wg-work").strip() == namespace
    status = json.loads(machine.succeed(read + "status"))["status"]
    assert status["selection"]["hostname"] == "nl102.nordvpn.com", status
    assert status["kernelPeer"]["public_key"] == "${second.public}" and status["lastHandshakeUnix"] > 0, status
    machine.fail("nsmaint wg work select-peer not-a-key ${first.transport}.2:51820")
    machine.fail("nsmaint wg work select-peer '${client.public}' ${first.transport}.2:51820")
    machine.wait_until_succeeds(launch + curl + url + " | grep -Fx second")

    # A responder exists outside the sandbox, but a peer with no handshake cannot reach it.
    machine.succeed("systemd-run --unit=direct ${pkgs.python3}/bin/python3 ${serve} direct ${first.transport}.1")
    machine.wait_until_succeeds(curl + "http://${first.transport}.1:8080/ | grep -Fx direct")
    machine.succeed("nsmaint wg work select-peer '${second.public}' ${second.transport}.2:51821")
    machine.fail(launch + curl + "http://${first.transport}.1:8080/")
    assert json.loads(machine.succeed("nsmaint wg work status"))["lastHandshakeUnix"] == 0
    after_host_routes = host_routes()
    assert after_host_routes == before_host_routes, (before_host_routes, after_host_routes)

    machine.succeed("nsmaint wg work select-peer '${second.public}' ${second.transport}.2:51820")
    machine.succeed("systemctl stop running-app.service; systemctl restart nslaunch-wg-work.service")
    machine.wait_until_succeeds(launch + curl + url + " | grep -Fx second")
    machine.succeed("nsmaint wg work apply-exit")
    machine.wait_until_succeeds(launch + curl + url + " | grep -Fx first")
    assert json.loads(machine.succeed("nsmaint wg work status"))["selection"] == "configured default"
    machine.succeed("systemctl stop nslaunch-wg-work.service")
    machine.fail("test -e /run/netns/wg-work")
    machine.fail(launch + "true")

  '';
}
