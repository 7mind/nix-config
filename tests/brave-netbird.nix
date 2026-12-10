{ pkgs, resolved }:

let
  browserProbe = pkgs.writeTextFile {
    name = "brave-netbird-browser-probe";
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
                   "/run/dbus/system_bus_socket", "/run/netbird-brave/sock"):
          with socket.socket(socket.AF_UNIX) as connection:
              try:
                  connection.connect(path)
              except OSError:
                  blocked.append(path)
      print(json.dumps({
          "args": sys.argv[1:],
          "uid": os.getuid(),
          "netns": os.readlink("/proc/self/ns/net"),
          "resolv": open("/etc/resolv.conf").read(),
          "nsswitch": open("/etc/nsswitch.conf").read(),
          "blocked": blocked,
      }))
    '';
  };
  httpServer = pkgs.writeText "brave-netbird-http.py" ''
    import http.server
    import socket
    import sys

    body = sys.argv[1].encode()
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)
    class Server(http.server.HTTPServer):
        address_family = socket.AF_INET6
    Server(("::", int(sys.argv[2])), Handler).serve_forever()
  '';
  probeHome = "/home/browser/.local/share/nslaunch/profiles/legacy/home";
  guestBrave = "/home/sandbox/.config/BraveSoftware/Brave-Browser";
  resolverProbe = pkgs.writeText "brave-netbird-resolver-probe.py" ''
    from pathlib import Path
    import time

    TIMEOUT_SECONDS = 30
    POLL_INTERVAL_SECONDS = 0.1

    state = Path.home()
    resolver = Path("/etc/resolv.conf")
    state.joinpath("resolver-before").write_text(resolver.read_text())
    deadline = time.monotonic() + TIMEOUT_SECONDS
    while not state.joinpath("resolver-replaced").exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("host resolver replacement was not signalled")
        time.sleep(POLL_INTERVAL_SECONDS)
    result = state.joinpath("resolver-after")
    temporary = result.with_suffix(".tmp")
    temporary.write_text(resolver.read_text())
    temporary.replace(result)
  '';
  fixture = pkgs.writeShellScript "brave-netbird-fixture" ''
    set -euo pipefail
    ip addr add 198.51.100.10/32 dev lo
    ip addr add 1.1.1.1/32 dev lo
    ip addr add 2001:db8::10/128 dev lo
    ip addr add fd42:203::1/64 dev veth-nbbrave
    ip -n nbbrave addr add fd42:203::2/64 dev uplink
    # Give the fixture a working IPv6 path without kernel-generated NDP, which
    # intentionally has neither a root socket UID nor NetBird's transport mark.
    host_mac=$(< /sys/class/net/veth-nbbrave/address)
    ns_mac=$(ip -n nbbrave -j link show uplink | ${pkgs.python3}/bin/python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["address"])')
    ip -n nbbrave -6 neigh replace fd42:203::1 lladdr "$host_mac" dev uplink nud permanent
    ip -6 neigh replace fd42:203::2 lladdr "$ns_mac" dev veth-nbbrave nud permanent
    ${pkgs.python3}/bin/python3 ${httpServer} direct 8080 >/run/direct-http.log 2>&1 &
    ip netns exec nbbrave ${pkgs.python3}/bin/python3 ${httpServer} loopback 8081 >/run/loopback-http.log 2>&1 &

    ip netns add exit
    ip link add fixture type veth peer name eth0 netns exit
    ip addr add 10.204.0.1/30 dev fixture
    ip link set fixture up
    ip -n exit addr add 10.204.0.2/30 dev eth0
    ip -n exit link set eth0 up
    ip -n exit link set lo up
    ip -n exit addr add 198.51.100.10/32 dev lo
    ip -n exit addr add 2001:db8::10/128 dev lo
    ip -n exit addr add 1.1.1.1/32 dev lo
    ip -n exit link add wg-exit type wireguard
    ip -n exit addr add 10.250.0.1/32 dev wg-exit
    ip -n exit addr add fd42:250::1/128 dev wg-exit
    ip -n exit link set wg-exit up
    ip -n exit route add 10.250.0.2/32 dev wg-exit
    ip -n exit route add fd42:250::2/128 dev wg-exit
    umask 077
    wg genkey > /run/exit.key
    wg genkey > /run/browser.key
    exit_key=$(wg pubkey < /run/exit.key)
    browser_key=$(wg pubkey < /run/browser.key)
    ip netns exec exit wg set wg-exit private-key /run/exit.key listen-port 51821 \
      peer "$browser_key" allowed-ips 10.250.0.2/32,fd42:250::2/128
    ip -n nbbrave link add nb-brave type wireguard
    ip -n nbbrave addr add 10.250.0.2/32 dev nb-brave
    ip -n nbbrave addr add fd42:250::2/128 dev nb-brave
    ip -n nbbrave link set nb-brave up
    ip netns exec nbbrave wg set nb-brave private-key /run/browser.key listen-port 51821 fwmark 0x1bd00 \
      peer "$exit_key" allowed-ips 0.0.0.0/0,::/0 endpoint 10.204.0.2:51821 persistent-keepalive 1
    ip -n nbbrave route add 10.204.0.2/32 via 10.203.0.1
    ip -n nbbrave route add default dev nb-brave table 7120
    ip -n nbbrave rule add priority 105 table main suppress_prefixlength 0
    ip -n nbbrave rule add priority 110 not fwmark 0x1bd00 table 7120
    ${pkgs.dnsmasq}/bin/dnsmasq --no-resolv --bind-interfaces \
      --listen-address=1.1.1.1 --address=/bootstrap.test/192.0.2.53 --pid-file=/run/bootstrap-dns.pid
    ip -n nbbrave -6 route add default dev nb-brave table 7120
    ip -n nbbrave -6 rule add priority 105 table main suppress_prefixlength 0
    ip -n nbbrave -6 rule add priority 110 not fwmark 0x1bd00 table 7120
    ip netns exec exit ${pkgs.python3}/bin/python3 ${httpServer} exit 8080 >/run/exit-http.log 2>&1 &
    ip netns exec exit ${pkgs.dnsmasq}/bin/dnsmasq --no-resolv --bind-interfaces \
      --listen-address=1.1.1.1 --address=/exit.test/198.51.100.10 \
      --address=/v6.exit.test/2001:db8::10 --local=/v6.exit.test/ --pid-file=/run/exit-dns.pid
  '';
in
pkgs.testers.runNixOSTest {
  name = "brave-netbird${pkgs.lib.optionalString resolved "-resolved"}";
  requiredFeatures.kvm = false;
  qemu.forceAccel = false;

  nodes.machine = { ... }: {
    imports = [ ../modules/nixos/nslaunch.nix ];
    users.users.browser = {
      isNormalUser = true;
      uid = 1000;
    };
    smind.nslaunch.profiles.legacy = {
      user = "browser";
      slot = 0;
      nb = {
        managementUrl = "https://management.invalid";
        exitNetwork = "browser-exit";
      };
      brave.package = browserProbe;
    };
    # Run the real daemon without external enrollment; a local WireGuard exit
    # exercises the firewall independently of an uncontrollable management API.
    services.netbird.clients.brave.autoStart = false;
    services.resolved.enable = resolved;
    networking.firewall.allowedTCPPorts = [ 53 8080 ];
    networking.firewall.allowedUDPPorts = [ 51821 ];
    environment.systemPackages = with pkgs; [ curl iproute2 nftables wireguard-tools util-linux ];
    virtualisation.memorySize = 1536;
  };

  # Behavioral-Active Effectual Good-Communication; specified routing contract.
  testScript = ''
    import json
    from datetime import timedelta

    start_all()
    machine.wait_for_unit("netbird-brave.service")
    machine.succeed("install -d -o browser -g users -m 0700 /run/probe-runtime")
    launch = "runuser -u browser -- env XDG_RUNTIME_DIR=/run/probe-runtime nslaunch nb legacy brave"
    curl = "${pkgs.curl}/bin/curl --noproxy '*' --max-time 4 --silent --show-error --fail"
    raw = "ip netns exec nbbrave runuser -u browser -- "
    dns_lookup = "${pkgs.python3}/bin/python3 -c 'import socket; print(socket.getaddrinfo(\"uncached.exit.test\", 8080))'"
    machine.succeed("systemctl is-active brave-netbird-namespace.service")
    daemon_pid = machine.succeed("systemctl show netbird-brave.service --property=MainPID --value").strip()
    machine.succeed(f"nsenter -t {daemon_pid} -n -m grep -q 'nameserver 1.1.1.1' /etc/resolv.conf")
    ${pkgs.lib.optionalString resolved ''
      # Regression: resolved atomically replaces its stub file after link changes.
      machine.succeed("cp /run/systemd/resolve/stub-resolv.conf /run/systemd/resolve/stub-resolv.conf.next; mv -f /run/systemd/resolve/stub-resolv.conf.next /run/systemd/resolve/stub-resolv.conf")
      machine.succeed(f"nsenter -t {daemon_pid} -n -m grep -q 'nameserver 1.1.1.1' /etc/resolv.conf")
    ''}
    machine.succeed("grep -Eq '\"DisableIPv6\"[[:space:]]*:[[:space:]]*false' /var/lib/netbird-brave/config.json")
    record = json.loads(machine.succeed(launch + " 'https://example.test/a b'"))
    assert record["uid"] == 1000
    assert record["args"][0] == "--user-data-dir=${guestBrave}"
    assert record["args"][-1] == "https://example.test/a b"
    assert record["netns"] == machine.succeed("ip netns exec nbbrave readlink /proc/self/ns/net").strip()
    assert record["netns"] != machine.succeed("readlink /proc/1/ns/net").strip()
    assert "nameserver 1.1.1.1" in record["resolv"]
    assert "use-vc" not in record["resolv"]
    ${pkgs.lib.optionalString resolved ''
      # Regression: an already-running browser must retain its own resolver.
      machine.execute(launch + " --probe-command ${pkgs.python3}/bin/python3 ${resolverProbe} > /run/resolver-probe.log 2>&1 &")
      machine.wait_until_succeeds("test -e ${probeHome}/resolver-before")
      machine.succeed("cp /run/systemd/resolve/stub-resolv.conf /run/systemd/resolve/stub-resolv.conf.next && mv -f /run/systemd/resolve/stub-resolv.conf.next /run/systemd/resolve/stub-resolv.conf && touch ${probeHome}/resolver-replaced")
      machine.wait_until_succeeds("test -e ${probeHome}/resolver-after")
      assert "nameserver 1.1.1.1" in machine.succeed("cat ${probeHome}/resolver-after")
    ''}
    assert "hosts: files dns" in record["nsswitch"]
    assert len(record["blocked"]) == 4
    machine.fail("nslaunch nb legacy brave")
    status, output = machine.execute(launch + " --probe-command ${pkgs.python3}/bin/python3 -c 'import socket; socket.socket().setsockopt(socket.SOL_SOCKET, socket.SO_MARK, 0x1bd00)' 2>&1")
    assert status != 0 and "PermissionError" in output
    machine.succeed("systemctl stop brave-netbird-network-policy.timer")
    machine.succeed("systemctl stop netbird-brave.service")
    machine.execute("systemctl start brave-netbird-network-policy.service")
    machine.succeed("! systemctl is-active --quiet netbird-brave.service")
    machine.fail(launch)
    machine.succeed("systemctl start netbird-brave.service; systemctl start brave-netbird-network-policy.timer")
    machine.wait_for_unit("netbird-brave.service")
    machine.fail(launch + " --probe-command " + curl + " http://198.51.100.10:8080")
    host_dns = machine.succeed("cat /etc/resolv.conf")
    host_rules = machine.succeed("ip -4 rule show")

    machine.succeed("${fixture}")
    try:
        machine.wait_until_succeeds("ip netns exec nbbrave " + curl + " http://198.51.100.10:8080 | grep -qx exit", timeout=timedelta(seconds=60))
    except Exception:
        for command in [
            "ip -4 route; iptables-save",
            "ip -n nbbrave route show table all; ip -n nbbrave rule; ip -n nbbrave route get 198.51.100.10 uid 0; ip -n nbbrave route get 10.204.0.2 mark 0x1bd00; ip -n nbbrave neigh; ip netns exec nbbrave wg show; ip netns exec nbbrave nft list ruleset",
            "ip netns exec exit ip route; ip netns exec exit wg show",
            "cat /run/direct-http.log /run/exit-http.log; journalctl -u netbird-brave --no-pager -n 30",
        ]:
            print(machine.succeed(command))
        raise
    daemon_pid = machine.succeed("systemctl show netbird-brave.service --property=MainPID --value").strip()
    # Regression: bootstrap DNS must work without an exit peer or underlay UDP DNS.
    bootstrap_dns = "${pkgs.python3}/bin/python3 -c 'import socket; print(socket.gethostbyname(\"bootstrap.test\"))'"
    machine.succeed("ip netns exec nbbrave wg set nb-brave peer $(wg pubkey < /run/exit.key) remove")
    status, output = machine.execute(launch + " --probe-command " + dns_lookup + " 2>&1")
    assert status != 0 and "socket.gaierror" in output
    machine.succeed(f"nsenter -t {daemon_pid} -n -m timeout 8 " + bootstrap_dns + " | grep -qx 192.0.2.53")
    machine.fail(launch + " --probe-command " + bootstrap_dns)
    machine.succeed("ip netns exec nbbrave wg set nb-brave peer $(wg pubkey < /run/exit.key) allowed-ips 0.0.0.0/0,::/0 endpoint 10.204.0.2:51821 persistent-keepalive 1")
    machine.succeed(launch + " --probe-command " + curl + " http://exit.test:8080 | grep -qx exit")
    machine.fail(launch + " --probe-command " + curl + " http://127.0.0.1:8081")
    machine.succeed(launch + " --probe-command " + curl + " -6 'http://[2001:db8::10]:8080' | grep -qx exit")
    machine.succeed(launch + " --probe-command " + curl + " -6 http://v6.exit.test:8080 | grep -qx exit")
    machine.succeed("ip -n nbbrave -6 route add 2001:db8::10/128 via fd42:203::1")
    machine.succeed("ip netns exec nbbrave " + curl + " -6 'http://[2001:db8::10]:8080' | grep -qx direct")
    machine.fail(launch + " --probe-command " + curl + " -6 'http://[2001:db8::10]:8080'")
    machine.succeed("ip -n nbbrave -6 route del 2001:db8::10/128")
    machine.succeed(curl + " http://198.51.100.10:8080 | grep -qx direct")

    machine.succeed(launch + " --probe-command " + dns_lookup)
    # Losing the exit route must not use the still-working direct uplink.
    machine.succeed("ip -n nbbrave route del default table 7120")
    machine.succeed("ip netns exec nbbrave " + curl + " http://198.51.100.10:8080 | grep -qx direct")
    machine.fail(launch + " --probe-command " + curl + " http://198.51.100.10:8080")
    status, output = machine.execute(launch + " --probe-command " + dns_lookup + " 2>&1")
    assert status != 0 and "socket.gaierror" in output
    machine.succeed("ip -n nbbrave route add default dev nb-brave table 7120")
    machine.succeed(launch + " --probe-command " + curl + " http://exit.test:8080 | grep -qx exit")
    machine.succeed("systemctl restart firewall.service")
    machine.succeed(launch + " --probe-command " + curl + " http://exit.test:8080 | grep -qx exit")

    ${pkgs.lib.optionalString (pkgs.stdenv.hostPlatform.system == "x86_64-linux") ''
      # Test-only incognito avoids the known headless command/session-restore
      # defect: https://github.com/brave/brave-browser/issues/58627
      brave = "${pkgs.lib.getExe pkgs.brave} --headless=new --incognito --disable-gpu --disable-background-networking --no-first-run --no-default-browser-check --timeout=10000"
      direct_dom = machine.succeed("runuser -u browser -- " + brave + " --user-data-dir=/home/browser/brave-direct-probe --dump-dom http://198.51.100.10:8080", timeout=timedelta(seconds=30))
      assert ">direct<" in direct_dom
      dom = machine.succeed(launch + " --probe-command " + brave + " --user-data-dir=${guestBrave} --dump-dom http://exit.test:8080", timeout=timedelta(seconds=30))
      assert ">exit<" in dom
      v6_dom = machine.succeed(launch + " --probe-command " + brave + " --user-data-dir=${guestBrave} --dump-dom http://v6.exit.test:8080", timeout=timedelta(seconds=30))
      assert ">exit<" in v6_dom
    ''}
    machine.succeed("ip netns exec nbbrave sleep infinity >/run/held-ns.log 2>&1 & echo $! >/run/held-ns.pid")
    machine.succeed("systemctl stop netbird-brave.service")
    machine.fail(launch)
    machine.succeed("ip -n nbbrave link del nb-brave; ip -n nbbrave route replace default via 10.203.0.1")
    machine.fail(raw + curl + " http://198.51.100.10:8080")
    machine.succeed("systemctl start netbird-brave.service")
    old_daemon_pid = machine.succeed("systemctl show netbird-brave.service --property=MainPID --value").strip()
    machine.succeed("systemctl restart brave-netbird-namespace.service")
    machine.wait_for_unit("netbird-brave.service")
    daemon_pid = machine.succeed("systemctl show netbird-brave.service --property=MainPID --value").strip()
    assert daemon_pid != old_daemon_pid
    assert machine.succeed(f"readlink /proc/{daemon_pid}/ns/net").strip() == machine.succeed("ip netns exec nbbrave readlink /proc/self/ns/net").strip()
    machine.fail(raw + curl + " http://198.51.100.10:8080")
    machine.fail("nsenter -t $(cat /run/held-ns.pid) -n runuser -u browser -- " + curl + " http://198.51.100.10:8080")
    machine.succeed("kill $(cat /run/held-ns.pid)")
    assert machine.succeed("cat /etc/resolv.conf") == host_dns
    assert machine.succeed("ip -4 rule show") == host_rules
  '';
}
