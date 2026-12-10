{ pkgs }:

let
  netbirdFixture = pkgs.writeTextFile {
    name = "netbird-login-fixture";
    destination = "/bin/netbird";
    executable = true;
    meta.mainProgram = "netbird";
    text = ''
      #!${pkgs.python3}/bin/python3
      import http.server
      import json
      import os
      from pathlib import Path
      import sys
      import time

      state = Path(os.environ["NB_STATE_DIR"])
      arguments = sys.argv[1:]
      if arguments == ["service", "run"]:
          class Callback(http.server.BaseHTTPRequestHandler):
              def do_GET(self):
                  if self.path != "/?code=fixture-code&state=fixture-state":
                      self.send_error(400)
                      return
                  (state / "callback-received").write_text("authenticated")
                  self.send_response(200)
                  self.end_headers()
                  self.wfile.write(b"registered")
              def log_message(self, format, *args):
                  pass
          http.server.HTTPServer(("0.0.0.0", 53000), Callback).serve_forever()
      elif arguments[0] == "up":
          (state / "up-called").touch()
          if "--fail" in arguments:
              sys.exit(7)
          deadline = time.monotonic() + 15
          while "--hold" in arguments or not (state / "callback-received").exists():
              if time.monotonic() > deadline:
                  sys.exit("fixture login timed out")
              time.sleep(0.05)
      elif arguments == ["status", "--json"]:
          print(json.dumps({"management": {"connected": (state / "callback-received").exists(), "url": "https://management.invalid", "error": ""}}))
      elif arguments == ["networks", "ls"]:
          selected = "Selected" if (state / "exit-selected").exists() else "Not Selected"
          print("Available Networks:\n\n  - ID: browser-exit\n    Network: 0.0.0.0/0\n    Status: " + selected)
      elif arguments == ["networks", "select", "browser-exit"]:
          (state / "exit-selected").touch()
      else:
          sys.exit("unexpected fixture command")
    '';
  };
in
pkgs.testers.runNixOSTest {
  name = "brave-netbird-login";
  requiredFeatures.kvm = false;
  qemu.forceAccel = false;

  nodes.machine = { ... }: {
    imports = [ ../modules/nixos/nslaunch.nix ];
    users.users.browser.isNormalUser = true;
    services.resolved.enable = true;
    services.netbird.package = netbirdFixture;
    # Run selection explicitly so there is no race with the timer in this test.
    systemd.timers.brave-netbird-network-policy.enable = false;
    systemd.timers.netbird-ns-other-network-policy.enable = false;
    smind.nslaunch.profiles = let
      profile = {
        user = "browser";
        nb = {
          managementUrl = "https://management.invalid";
          exitNetwork = "browser-exit";
        };
        brave.package = pkgs.writeShellScriptBin "brave" "exit 0";
      };
    in {
      legacy = profile // { slot = 0; };
      other = profile // { slot = 7; };
    };
    environment.systemPackages = with pkgs; [ curl iproute2 python3 ];
    virtualisation.memorySize = 512;
  };

  # Behavioral-Active Effectual Good-Communication; synthetic OAuth callback.
  testScript = ''
    from datetime import timedelta

    login = "nsmaint nb legacy login"
    start_all()
    machine.wait_for_unit("netbird-brave.service")
    machine.wait_until_succeeds("ip netns exec nbbrave ss -H -ltn 'sport = :53000' | grep -q LISTEN")

    # A switch can start the policy before tmpfiles creates its shared lock directory.
    machine.succeed("rm -rf /run/nslaunch-netbird-policy")
    status, output = machine.execute("nsmaint nb legacy apply-exit")
    if status != 0:
        print(machine.succeed("journalctl -b -u brave-netbird-network-policy.service --no-pager -n 15"))
    assert status == 0, output
    machine.succeed("journalctl -b -u brave-netbird-network-policy.service --no-pager | grep -F 'pending: management disconnected; policy deferred'")
    machine.succeed("stat -c '%U:%a' /run/nslaunch-netbird-policy | grep -qx root:700")

    # Login must also work before any policy unit has initialized the directory.
    machine.succeed("systemctl stop nslaunch-netbird-policy-lock.service; rm -rf /run/nslaunch-netbird-policy")
    machine.succeed(login + " >/run/login.out 2>&1 & echo $! >/run/login.pid")
    machine.wait_for_file("/var/lib/netbird-brave/up-called", timeout=timedelta(seconds=10))
    listeners = machine.succeed("ss -H -ltn 'sport = :53000'").splitlines()
    assert len(listeners) == 1 and listeners[0].split()[3] == "127.0.0.1:53000"
    status, output = machine.execute("runuser -u browser -- curl --noproxy '*' --max-time 3 --fail --silent --show-error 'http://localhost:53000/?code=fixture-code&state=fixture-state' 2>&1")
    if status != 0:
        print(machine.succeed("cat /run/login.out"))
    assert status == 0 and output.strip() == "registered"
    machine.wait_for_file("/var/lib/netbird-brave/exit-selected", timeout=timedelta(seconds=10))
    machine.wait_until_succeeds("test -z \"$(ss -H -ltn 'sport = :53000')\"")
    assert "fixture-code" not in machine.succeed("cat /run/login.out")

    # Another profile gets an independent daemon, callback and selection.
    machine.wait_for_unit("netbird-ns-other.service")
    machine.wait_until_succeeds("ip netns exec nb-other ss -H -ltn 'sport = :53000' | grep -q LISTEN")
    machine.fail("test -f /var/lib/netbird-ns-other/callback-received")
    machine.succeed("nsmaint nb other login >/run/other-login.out 2>&1 &")
    machine.wait_for_file("/var/lib/netbird-ns-other/up-called", timeout=timedelta(seconds=10))
    machine.succeed("runuser -u browser -- curl --noproxy '*' --max-time 3 --fail --silent 'http://localhost:53000/?code=fixture-code&state=fixture-state'")
    machine.wait_for_file("/var/lib/netbird-ns-other/exit-selected", timeout=timedelta(seconds=10))
    machine.wait_until_succeeds("test -z \"$(ss -H -ltn 'sport = :53000')\"")
    # The fixture has no deselection operation. Treating the other profile as
    # an ordinary client would fail this policy run.
    machine.succeed("nsmaint nb legacy apply-exit")

    # An existing host-side login must not be hijacked by this helper.
    machine.succeed("rm /var/lib/netbird-brave/up-called")
    machine.succeed("${pkgs.python3}/bin/python3 -c 'import socket,time; listener=socket.create_server((\"127.0.0.1\",53000)); time.sleep(60)' >/run/occupied-port.out 2>&1 & echo $! >/run/occupied-port.pid")
    machine.wait_until_succeeds("ss -H -ltn 'sport = :53000' | grep -q LISTEN")
    machine.fail(login + " >/run/busy-login.out 2>&1", timeout=timedelta(seconds=10))
    machine.fail("test -f /var/lib/netbird-brave/up-called")
    machine.succeed("kill $(cat /run/occupied-port.pid)")
    machine.wait_until_succeeds("test -z \"$(ss -H -ltn 'sport = :53000')\"")

    # Both upstream failure and cancellation must release the callback port.
    status, _ = machine.execute(login + " --fail >/run/failed-login.out 2>&1")
    assert status == 7
    machine.succeed("rm /var/lib/netbird-brave/up-called")
    machine.succeed("test -z \"$(ss -H -ltn 'sport = :53000')\"")
    status, _ = machine.execute("timeout --kill-after=4s 5s " + login + " --hold >/run/cancelled-login.out 2>&1")
    assert status == 124
    machine.succeed("test -f /var/lib/netbird-brave/up-called")
    machine.wait_until_succeeds("test -z \"$(ss -H -ltn 'sport = :53000')\"")

    machine.succeed("rm /var/lib/netbird-brave/up-called")
    machine.succeed(login + " --hold >/run/terminated-login.out 2>&1 & echo $! >/run/terminated-login.pid")
    machine.wait_for_file("/var/lib/netbird-brave/up-called", timeout=timedelta(seconds=10))
    machine.succeed("kill -TERM $(cat /run/terminated-login.pid)")
    machine.wait_until_succeeds("test -z \"$(ss -H -ltn 'sport = :53000')\"", timeout=timedelta(seconds=2))
  '';
}
