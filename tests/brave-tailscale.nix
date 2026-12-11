{ pkgs, resolved }:

let
  browserProbe = pkgs.writeTextFile {
    name = "brave-tailscale-browser-probe";
    destination = "/bin/brave";
    executable = true;
    meta.mainProgram = "brave";
    text = ''
      #!${pkgs.python3}/bin/python3
      import json
      import os
      import socket
      import subprocess
      import sys

      if "--probe-command" in sys.argv:
          command = sys.argv[sys.argv.index("--probe-command") + 1:]
          sys.exit(subprocess.run(command).returncode)

      blocked = []
      for path in ("/run/nscd/socket", "/run/systemd/resolve/io.systemd.Resolve",
                   "/run/dbus/system_bus_socket", "/run/tailscale-brave/tailscaled.sock"):
          with socket.socket(socket.AF_UNIX) as connection:
              try:
                  connection.connect(path)
              except OSError:
                  blocked.append(path)
      dconf_profile = os.environ.get("DCONF_PROFILE")
      button_layout = unrelated_setting = None
      if dconf_profile:
          def setting(key):
              return subprocess.check_output(["dconf", "read", key], text=True).strip()

          button_layout = setting("/org/gnome/desktop/wm/preferences/button-layout")
          unrelated_setting = setting("/org/gnome/desktop/interface/gtk-theme")
      print(json.dumps({
          "args": sys.argv[1:],
          "gtkTheme": os.environ.get("GTK_THEME"),
          "buttonLayout": button_layout,
          "unrelatedSetting": unrelated_setting,
          "uid": os.getuid(),
          "netns": os.readlink("/proc/self/ns/net"),
          "resolv": open("/etc/resolv.conf").read(),
          "nsswitch": open("/etc/nsswitch.conf").read(),
          "blocked": blocked,
      }))
    '';
  };
  httpServer = pkgs.writeText "brave-tailscale-http.py" ''
    import http.server
    import sys

    body = sys.argv[1].encode()
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)
    http.server.HTTPServer((sys.argv[2], int(sys.argv[3])), Handler).serve_forever()
  '';
  profileRoot = "/home/browser/.local/share/nslaunch/profiles/legacy";
  profileSuffix = ".config/BraveSoftware/Brave-Browser";
  legacyProfile = "/home/browser/.config/BraveSoftware/Brave-Browser-NetBird";
  holdInstance = pkgs.writeShellScript "isolated-instance-holder" ''
    set -euo pipefail
    exec 9>>${profileRoot}/active.lock
    flock -x 9
    printf '%s %s\n' "$(stat -Lc %i "/run/netns/$1")" "$(stat -Lc %d:%i /run/probe-runtime/nslaunch/legacy/tmp)" >${profileRoot}/active.lock
    flock -s 9
    exec sleep 600
  '';
  # The namespaced tailscaled is not enrolled in this test, so the exit path is
  # a stand-in: an interface named like the tunnel, towards a namespace that
  # holds the exit addresses and the MagicDNS resolver.
  fixture = pkgs.writeShellScript "brave-tailscale-fixture" ''
    set -euo pipefail
    ip addr add 198.51.100.10/32 dev lo
    setsid ${pkgs.python3}/bin/python3 ${httpServer} direct 198.51.100.10 8080 >/run/direct-http.log 2>&1 &
    ip netns exec tsbrave setsid ${pkgs.python3}/bin/python3 ${httpServer} loopback 127.0.0.1 8081 >/run/loopback-http.log 2>&1 &

    ip netns add exit
    ip -n tsbrave link add ts-brave type veth peer name exit0 netns exit
    ip -n tsbrave addr add 100.64.0.2/32 dev ts-brave
    ip -n tsbrave link set ts-brave up
    ip -n exit addr add 100.64.0.1/32 dev exit0
    ip -n exit link set exit0 up
    ip -n exit link set lo up
    ip -n exit addr add 198.51.100.10/32 dev lo
    ip -n exit addr add 100.100.100.100/32 dev lo
    ip -n exit route add default dev exit0
    # The guard rejects kernel-generated neighbour discovery, which a tunnel
    # device does not need; pin the neighbours of the stand-in instead.
    tunnel_mac=$(ip -n tsbrave -j link show ts-brave | ${pkgs.python3}/bin/python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["address"])')
    exit_mac=$(ip -n exit -j link show exit0 | ${pkgs.python3}/bin/python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["address"])')
    ip -n tsbrave neigh replace 100.64.0.1 lladdr "$exit_mac" dev ts-brave nud permanent
    ip -n exit neigh replace 100.64.0.2 lladdr "$tunnel_mac" dev exit0 nud permanent
    ip -n tsbrave route replace default dev ts-brave
    # The idle daemon sends nothing over the uplink, so its gateway neighbour
    # would go stale and delay the first direct packet past curl's timeout.
    host_mac=$(< /sys/class/net/veth-tsbrave/address)
    ns_mac=$(ip -n tsbrave -j link show uplink | ${pkgs.python3}/bin/python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["address"])')
    ip -n tsbrave neigh replace 10.205.0.1 lladdr "$host_mac" dev uplink nud permanent
    ip neigh replace 10.205.0.2 lladdr "$ns_mac" dev veth-tsbrave nud permanent

    ip netns exec exit setsid ${pkgs.python3}/bin/python3 ${httpServer} exit 198.51.100.10 8080 >/run/exit-http.log 2>&1 &
    ip netns exec exit ${pkgs.dnsmasq}/bin/dnsmasq --no-resolv --bind-interfaces \
      --listen-address=100.100.100.100 --address=/exit.test/198.51.100.10 --pid-file=/run/exit-dns.pid
  '';
in
pkgs.testers.runNixOSTest {
  name = "brave-tailscale${pkgs.lib.optionalString resolved "-resolved"}";
  requiredFeatures.kvm = false;
  qemu.forceAccel = false;

  nodes.machine = { ... }: {
    imports = [ ../modules/nixos/nslaunch.nix ];
    users.users.browser = {
      isNormalUser = true;
      uid = 1000;
    };
    smind.nslaunch.profiles = {
      legacy = {
        user = "browser";
        slot = 0;
        ts = { authKeyFile = "/var/lib/tailscale-brave/authkey"; exitNode = "test-exit"; };
        brave.package = browserProbe;
        apps.probe = {
          package = browserProbe;
          name = "Sandbox Probe";
          icon = "utilities-terminal";
        };
      };
      other = {
        user = "browser";
        slot = 7;
        ts = { authKeyFile = "/var/lib/tailscale-ns-other/authkey"; exitNode = "other-exit"; };
        brave.package = browserProbe;
      };
    };
    # The host daemon must stay untouched by the namespaced one.
    services.tailscale.enable = true;
    services.resolved.enable = resolved;
    networking.firewall.allowedTCPPorts = [ 53 8080 ];
    environment.systemPackages = with pkgs; [ curl iproute2 nftables openssh util-linux ];
    virtualisation.memorySize = 1536;
  };

  # Behavioral-Active Effectual Good-Communication; specified routing contract.
  testScript = ''
    import json

    start_all()
    machine.wait_for_unit("brave-tailscale-namespace.service")
    machine.wait_for_unit("tailscaled-brave.service")
    machine.wait_for_unit("tailscaled.service")
    run = "runuser -u browser -- nslaunch ts legacy "
    isolated = "runuser -u browser -- env XDG_RUNTIME_DIR=/run/probe-runtime nslaunch ts legacy "
    launch = isolated + "brave"
    other = "runuser -u browser -- nslaunch ts other "
    curl = "${pkgs.curl}/bin/curl --noproxy '*' --max-time 4 --silent --show-error --fail"
    raw = "ip netns exec tsbrave runuser -u browser -- "
    # Root is exempt from the guard, as the daemon is.
    root = "ip netns exec tsbrave "
    dns_lookup = "${pkgs.python3}/bin/python3 -c 'import socket; print(socket.getaddrinfo(\"uncached.exit.test\", 8080))'"
    namespace = machine.succeed("ip netns exec tsbrave readlink /proc/self/ns/net").strip()
    host_namespace = machine.succeed("readlink /proc/1/ns/net").strip()
    assert namespace != host_namespace
    machine.succeed("test \"$(stat -L -c %i /run/netns/tsbrave)\" = \"$(ip netns exec tsbrave stat -L -c %i /proc/self/ns/net)\"")
    machine.succeed("runuser -u browser -- stat -L -c %i /run/netns/tsbrave")

    # Both daemons run side by side on distinct sockets and state directories.
    machine.succeed("test -S /run/tailscale/tailscaled.sock")
    machine.succeed("test -S /run/tailscale-brave/tailscaled.sock")
    machine.succeed("test -d /var/lib/tailscale")
    machine.succeed("test -d /var/lib/tailscale-brave")
    machine.wait_for_unit("tailscaled-ns-other.service")
    machine.wait_until_succeeds("test -S /run/tailscale-ns-other/tailscaled.sock")
    machine.succeed("test -d /var/lib/tailscale-ns-other")
    other_namespace = machine.succeed(other + "readlink /proc/self/ns/net").strip()
    assert other_namespace == machine.succeed("ip netns exec ts-other readlink /proc/self/ns/net").strip()
    assert other_namespace not in (namespace, host_namespace)
    assert machine.succeed(run + "readlink /proc/self/ns/net").strip() == namespace
    assert machine.succeed(run + "printf '<%s>\\n' 'space and ;' '$literal' \"\"").splitlines() == ['<space and ;>', '<$literal>', '<>']
    machine.succeed("runuser -u browser -- sh -c 'mkdir -m 700 ~/.ssh; printf \"Host *\\n  ControlMaster auto\\n  ControlPath /tmp/host-ssh.sock\\n\" > ~/.ssh/config'")
    machine.succeed("runuser -u browser -- ssh -G example.test | grep -Fx 'controlpath /tmp/host-ssh.sock'")
    machine.succeed(run + "ssh -G example.test | grep -q '^hostname example.test$'")
    machine.fail(run + "ssh -G example.test | grep -Fx 'controlpath /tmp/host-ssh.sock'")

    machine.succeed("install -d -o browser -g users -m 0700 /run/probe-runtime")
    app = isolated + "probe "
    check = json.loads(machine.succeed(app + "'argument with spaces'"))
    assert check["uid"] == 1000 and check["netns"] == namespace, check
    assert check["args"] == ["argument with spaces"], check
    assert "nameserver 100.100.100.100" in check["resolv"] and len(check["blocked"]) == 4, check
    machine.succeed(app + "--probe-command /bin/sh -c 'test \"$HOME\" = /home/sandbox && test ! -e /home/browser/.ssh/config && touch profile-marker'")
    machine.succeed("test -f /home/browser/.local/share/nslaunch/profiles/legacy/home/profile-marker")
    machine.succeed("grep -Eq '^Exec=.* ts legacy probe %U$' /run/current-system/sw/share/applications/nslaunch-ts-legacy-probe.desktop")
    enter = "/run/wrappers/bin/nslaunch-enter-netns"
    machine.fail(f"runuser -u nobody -- {enter} tsbrave ${pkgs.coreutils}/bin/true")
    machine.fail(f"runuser -u browser -- {enter} unknown ${pkgs.coreutils}/bin/true")
    machine.fail(f"{enter} tsbrave ${pkgs.coreutils}/bin/true")
    privileges = machine.succeed(f"runuser -u browser -- {enter} tsbrave ${pkgs.coreutils}/bin/cat /proc/self/status")
    fields = dict(line.split(':', 1) for line in privileges.splitlines() if ':' in line)
    assert all(int(fields[key], 16) == 0 for key in ('CapInh', 'CapPrm', 'CapEff', 'CapAmb')), fields
    assert fields['NoNewPrivs'].strip() == '1', fields
    machine.fail("runuser -u browser -- nslaunch ts missing true")
    machine.fail("runuser -u browser -- nslaunch nb legacy true")
    machine.fail("nslaunch ts legacy true")
    root_status = json.loads(machine.succeed("nsmaint ts legacy status --json"))
    owner_control = "runuser -u browser -- nsmaint ts legacy desktop "
    result = json.loads(machine.succeed(owner_control + "status"))["status"]
    assert result["state"] == root_status["BackendState"], result
    assert result["exit"] is None and result["defaultExit"] == "test-exit", result
    machine.fail("runuser -u nobody -- nsmaint ts legacy desktop status")
    status, output = machine.execute(owner_control + "connect")
    assert status != 0 and "check enrollment" in json.loads(output)["error"], output

    # Enrollment without a readable key file fails and says so; the exit node
    # reconciliation stays pending until the client is enrolled.
    machine.succeed("systemctl is-failed tailscale-brave-enroll.service")
    machine.succeed("journalctl -u tailscale-brave-enroll.service | grep -F 'is not readable'")
    machine.succeed("systemctl start tailscale-brave-exit-node.service")
    machine.succeed("systemctl show tailscale-brave-exit-node.service --property=ExecMainStatus --value | grep -qx 75")

    daemon_pid = machine.succeed("systemctl show tailscaled-brave.service --property=MainPID --value").strip()
    assert machine.succeed(f"readlink /proc/{daemon_pid}/ns/net").strip() == namespace
    machine.succeed(f"nsenter -t {daemon_pid} -n -m grep -q 'nameserver 1.1.1.1' /etc/resolv.conf")
    machine.succeed(f"nsenter -t {daemon_pid} -n -m grep -q 'use-vc' /etc/resolv.conf")
    machine.succeed(f"nsenter -t {daemon_pid} -n -m test ! -e /run/dbus/system_bus_socket")
    machine.succeed("test ! -e /var/lib/tailscale-brave/authkey")
    host_dns = machine.succeed("cat /etc/resolv.conf")
    host_rules = machine.succeed("ip -4 rule show")

    legacy_profile = "${legacyProfile}"
    migrated_profile = "${profileRoot}/home/${profileSuffix}"
    machine.succeed(f"runuser -u browser -- sh -c 'mkdir -p {legacy_profile}; printf old-data > {legacy_profile}/Local\\ State'")
    status, output = machine.execute(launch + " 2>&1")
    assert status != 0 and "nsmaint migrate-brave legacy" in output, output
    machine.fail(f"test -e {migrated_profile}")
    machine.fail("nsmaint migrate-brave legacy")
    machine.succeed("runuser -u browser -- nsmaint migrate-brave legacy")
    machine.succeed(f"cmp '{legacy_profile}/Local State' '{migrated_profile}/Local State'")
    machine.fail("runuser -u browser -- nsmaint migrate-brave legacy")

    record = json.loads(machine.succeed(launch + " 'https://example.test/a b'"))
    assert record["uid"] == 1000
    assert record["args"][0] == "--user-data-dir=/home/sandbox/${profileSuffix}"
    assert "--class=brave-tailscale" in record["args"]
    assert record["args"][-1] == "https://example.test/a b"
    assert record["netns"] == namespace
    assert "nameserver 100.100.100.100" in record["resolv"]
    assert "hosts: files dns" in record["nsswitch"]
    assert len(record["blocked"]) == 4
    assert record["gtkTheme"] is None and record["buttonLayout"] is None
    gnome = "runuser -u browser -- env XDG_RUNTIME_DIR=/run/probe-runtime XDG_CONFIG_HOME=/run/probe-runtime/settings XDG_CURRENT_DESKTOP=GNOME GSETTINGS_BACKEND=keyfile GTK_THEME=HostOnly "
    gsettings = "${pkgs.glib.bin}/bin/gsettings --schemadir ${pkgs.glib.makeSchemaPath pkgs.gsettings-desktop-schemas "gsettings-desktop-schemas-${pkgs.gsettings-desktop-schemas.version}"} set "
    machine.succeed(gnome + gsettings + "org.gnome.desktop.interface gtk-theme HostOnly")
    for preference, expected, layout in [("prefer-dark", "Adwaita:dark", ":minimize,maximize,close"),
                                         ("prefer-light", None, "close,minimize,maximize:"),
                                         ("default", None, ":close")]:
        machine.succeed(gnome + gsettings + "org.gnome.desktop.interface color-scheme " + preference)
        machine.succeed(gnome + gsettings + "org.gnome.desktop.wm.preferences button-layout " + layout)
        brave_settings = json.loads(machine.succeed(gnome + "nslaunch ts legacy brave"))
        probe_settings = json.loads(machine.succeed(gnome + "nslaunch ts legacy probe"))
        assert brave_settings["gtkTheme"] == expected and brave_settings["buttonLayout"] == f"'{layout}'", brave_settings
        assert brave_settings["unrelatedSetting"] == "", brave_settings
        assert probe_settings["gtkTheme"] is None and probe_settings["buttonLayout"] is None, probe_settings
    machine.succeed(gnome + gsettings + "org.gnome.desktop.wm.preferences button-layout 'invalid;layout'")
    brave_settings = json.loads(machine.succeed(gnome + "nslaunch ts legacy brave 2>/run/invalid-layout.log"))
    assert brave_settings["buttonLayout"] is None, brave_settings
    machine.succeed("grep -F 'invalid GNOME title-bar layout' /run/invalid-layout.log")
    machine.fail("nslaunch ts legacy brave")

    # Unenrolled, the namespace has no tunnel: the browser has no route at all.
    machine.fail(launch + " --probe-command " + curl + " http://198.51.100.10:8080")

    # The profile is shared with the other isolated instance: a launch must not
    # be forwarded to an instance of another namespace. That instance is
    # simulated by taking the lock its launcher takes.
    lock = "${profileRoot}/active.lock"
    free = "flock -n " + lock + " true"
    machine.wait_until_succeeds(free)
    machine.succeed("ip netns add nbbrave")
    machine.execute("ip netns exec nbbrave ${holdInstance} nbbrave >/run/held-nbbrave.log 2>&1 & echo $! >/run/held-nbbrave.pid")
    machine.wait_until_succeeds("grep -q \"^$(stat -L -c %i /run/netns/nbbrave) \" " + lock)
    machine.fail(free)
    machine.succeed("install -d -o browser -g users -m 0700 /run/other-probe-runtime")
    status, output = machine.execute(launch.replace("/run/probe-runtime", "/run/other-probe-runtime") + " 2>&1")
    assert status != 0 and "close apps using the other VPN" in output, output
    machine.succeed("kill $(cat /run/held-nbbrave.pid)")
    machine.wait_until_succeeds(free)
    # An instance of the requested namespace may receive the launch.
    machine.execute("ip netns exec tsbrave ${holdInstance} tsbrave >/run/held-tsbrave.log 2>&1 & echo $! >/run/held-tsbrave.pid")
    machine.wait_until_succeeds("grep -q \"^$(stat -L -c %i /run/netns/tsbrave) \" " + lock)
    assert json.loads(machine.succeed(launch))["netns"] == namespace
    status, output = machine.execute(launch.replace("/run/probe-runtime", "/run/other-probe-runtime") + " 2>&1")
    assert status != 0 and "other VPN or desktop runtime" in output, output
    machine.succeed("kill $(cat /run/held-tsbrave.pid)")
    machine.wait_until_succeeds(free)
    # A real launch holds the lock until its browser is gone, and a second
    # launch in the same namespace is forwarded to it.
    machine.execute(launch + " --probe-command ${pkgs.coreutils}/bin/sleep 60 >/run/held-launch.log 2>&1 &")
    machine.wait_until_fails(free, timeout=60)
    inventory = "runuser -u browser -- env XDG_RUNTIME_DIR=/run/probe-runtime nsmaint desktop-apps"
    machine.wait_until_succeeds(inventory + " | grep -q Brave")
    assert json.loads(machine.succeed(inventory)) == [{"profile": "legacy", "backend": "ts", "app": "Brave"}]
    declarations = json.loads(machine.succeed("runuser -u browser -- nsmaint desktop-profiles"))
    assert {(item["name"], item["tailscale"]) for item in declarations} == {("legacy", True), ("other", True)}
    legacy_apps = next(item["apps"] for item in declarations if item["name"] == "legacy")
    assert {(app["profile"], app["backend"], app["appId"]) for app in legacy_apps} == {
        ("legacy", "ts", "brave"), ("legacy", "ts", "probe"),
    }, legacy_apps
    browser = next(app for app in legacy_apps if app["appId"] == "brave")
    running, = json.loads(machine.succeed(inventory.replace("desktop-apps", "desktop-restore-state")))["running"]
    assert {key: running[key] for key in browser} == browser, running
    assert running["panelIcon"] and running["showWhileVisible"], running
    assert json.loads(machine.succeed(launch))["netns"] == namespace
    machine.execute("pkill -u browser -f -- '--probe-command' || true")
    machine.wait_until_succeeds(free, timeout=60)
    assert json.loads(machine.succeed(inventory)) == []

    # The exit-node timer can start the daemon while the test tries to stop it.
    machine.succeed("systemctl stop tailscale-brave-exit-node.timer tailscale-brave-exit-node.service")
    machine.succeed("systemctl stop tailscaled-brave.service")
    machine.fail("systemctl is-active --quiet tailscaled-brave.service")
    machine.fail(launch)
    machine.succeed("systemctl start tailscaled-brave.service tailscale-brave-exit-node.timer")
    machine.wait_for_unit("tailscaled-brave.service")
    machine.wait_until_succeeds("test -S /run/tailscale-brave/tailscaled.sock")

    # The shipped unit was exercised above. It owns a kernel TUN named
    # ts-brave, which the stand-in tunnel has to take, so the routing checks
    # run with a placeholder process keeping the unit active.
    machine.succeed("mkdir -p /run/systemd/system/tailscaled-brave.service.d")
    machine.succeed("printf '[Service]\\nExecStart=\\nExecStart=${pkgs.coreutils}/bin/sleep infinity\\n' > /run/systemd/system/tailscaled-brave.service.d/zz-stand-in.conf")
    machine.succeed("systemctl daemon-reload")
    machine.succeed("systemctl restart tailscaled-brave.service")
    machine.succeed("systemctl is-active tailscaled-brave.service")

    machine.succeed("${fixture}")
    # The fixture starts the servers in the background and does not wait for them.
    machine.wait_until_succeeds("ss -ltn | grep -q '198.51.100.10:8080'")
    machine.wait_until_succeeds("ip netns exec tsbrave ss -ltn | grep -q '127.0.0.1:8081'")
    machine.wait_until_succeeds("ip netns exec exit ss -ltn | grep -q '198.51.100.10:8080'")
    machine.succeed(run + curl + " http://exit.test:8080 | grep -qx exit")
    machine.succeed(app + "--probe-command " + curl + " http://exit.test:8080 | grep -qx exit")
    machine.succeed(launch + " --probe-command " + curl + " http://198.51.100.10:8080 | grep -qx exit")
    machine.fail(other + curl + " http://198.51.100.10:8080")
    machine.fail(launch + " --probe-command " + curl + " http://127.0.0.1:8081")
    # A more specific route over the uplink does not become a way out.
    machine.succeed("ip -n tsbrave route add 198.51.100.10/32 via 10.205.0.1")
    machine.succeed(root + curl + " http://198.51.100.10:8080 | grep -qx direct")
    machine.fail(launch + " --probe-command " + curl + " http://198.51.100.10:8080")
    machine.succeed("ip -n tsbrave route del 198.51.100.10/32")
    # Losing the tunnel route leaves the browser without one.
    machine.succeed("ip -n tsbrave route replace default via 10.205.0.1")
    machine.succeed(root + curl + " http://198.51.100.10:8080 | grep -qx direct")
    machine.fail(launch + " --probe-command " + curl + " http://198.51.100.10:8080")
    machine.fail(app + "--probe-command " + curl + " http://198.51.100.10:8080")
    status, output = machine.execute(launch + " --probe-command " + dns_lookup + " 2>&1")
    assert status != 0 and "socket.gaierror" in output
    machine.succeed("ip -n tsbrave route replace default dev ts-brave")
    machine.succeed(launch + " --probe-command " + curl + " http://exit.test:8080 | grep -qx exit")
    machine.succeed("systemctl is-active tailscaled-brave.service")
    machine.succeed("ip -n tsbrave -d link show ts-brave | grep -q veth")
    machine.succeed("systemctl restart firewall.service")
    machine.succeed(launch + " --probe-command " + curl + " http://exit.test:8080 | grep -qx exit")
    machine.wait_until_succeeds(free)

    # A recreated namespace is a new one: the daemon moves, the browser is not
    # forwarded into the held old namespace.
    machine.succeed("ip -n tsbrave link del ts-brave; ip -n tsbrave route replace default via 10.205.0.1")
    machine.succeed("ip netns exec tsbrave sleep infinity >/run/held-ns.log 2>&1 & echo $! >/run/held-ns.pid")
    old_daemon_pid = machine.succeed("systemctl show tailscaled-brave.service --property=MainPID --value").strip()
    machine.succeed("systemctl restart brave-tailscale-namespace.service")
    machine.wait_for_unit("tailscaled-brave.service")
    daemon_pid = machine.succeed("systemctl show tailscaled-brave.service --property=MainPID --value").strip()
    assert daemon_pid != old_daemon_pid
    new_namespace = machine.succeed("ip netns exec tsbrave readlink /proc/self/ns/net").strip()
    assert new_namespace != namespace
    assert machine.succeed(f"readlink /proc/{daemon_pid}/ns/net").strip() == new_namespace
    assert json.loads(machine.succeed(launch))["netns"] == new_namespace
    machine.fail(raw + curl + " http://198.51.100.10:8080")
    machine.fail("nsenter -t $(cat /run/held-ns.pid) -n runuser -u browser -- " + curl + " http://198.51.100.10:8080")
    machine.succeed("kill $(cat /run/held-ns.pid)")

    machine.succeed("systemctl is-active tailscaled.service")
    assert machine.succeed("cat /etc/resolv.conf") == host_dns
    assert machine.succeed("ip -4 rule show") == host_rules
  '';
}
