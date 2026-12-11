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
            self.wfile.write(sys.argv[1].encode())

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
      --listen-address=10.77.0.1 --address=/exit.test/10.77.0.1 --pid-file=/run/${name}-dns.pid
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
      wg = {
        privateKeyFile = "/etc/wg-fixture/client";
        address = "10.77.0.2/32";
        dns = "10.77.0.1";
        peerPublicKey = first.public;
        peerEndpoints = [ "${first.transport}.2:51820" ];
      };
      apps.slack = {
        package = probe;
        name = "Slack Probe";
        icon = "utilities-terminal";
        gnomeAppearance = true;
        gnomeRestoreIcon = true;
        mimeTypes = [ "x-scheme-handler/slack" ];
        legacyConfigDir = "Slack";
      };
    };
    networking.dhcpcd.denyInterfaces = [ "peer-first" "peer-second" ];
    environment.etc."wg-fixture/client" = { text = client.private; mode = "0400"; };
    environment.etc."wg-fixture/first" = { text = first.private; mode = "0400"; };
    environment.etc."wg-fixture/second" = { text = second.private; mode = "0400"; };
    environment.systemPackages = [ pkgs.curl pkgs.iproute2 pkgs.wireguard-tools ];
  };

  # Behavioral-Active Effectual Good-Communication: kernel WireGuard and controlled peers.
  testScript = ''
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
    assert {link["ifname"] for link in json.loads(machine.succeed("ip -n wg-work -j link"))} == {"lo", "wg-1"}
    machine.fail("ip link show wg-1")
    machine.fail("runuser -u nobody -- nslaunch wg work true")
    machine.fail("runuser -u browser -- nsmaint wg work apply-exit")
    machine.fail("nsmaint wg work exits nl")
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
    machine.succeed("nsmaint wg work select-peer '${second.public}' ${second.transport}.2:51820")
    machine.wait_until_succeeds(f"grep -Fx second {path}/exits")
    assert machine.succeed(f"head -1 {path}/watcher") == watcher
    assert machine.succeed("systemctl show -p MainPID --value running-app.service") == app_main_pid
    assert machine.succeed("stat -Lc %i /run/netns/wg-work").strip() == namespace
    status = json.loads(machine.succeed("nsmaint wg work status"))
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
