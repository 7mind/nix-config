{ pkgs }:

let
  # Test-only WireGuard keys, never used outside the VM.
  clientPrivate = "qHtVYdqnMXIejokV/Lw0FasWvR71gicY5PI7olFsXkU=";
  peerPublic = "IB78CifYS1Q1KQOjV1BfvPObTZvJNSW/RbRU5bforg8=";
  probeApp = pkgs.writeShellScriptBin "probe" ''
    set -euo pipefail
    printf 'profile=%s\n' "''${NSLAUNCH_PROFILE:-unset}"
    printf 'backend=%s\n' "''${NSLAUNCH_BACKEND:-unset}"
    printf 'home=%s\n' "$HOME"
    printf 'marker' > "$HOME/probe-ran"
    if [[ ''${1:-} == curl-remote ]]; then
      exec ${pkgs.curl}/bin/curl --noproxy '*' -4 -fsS --max-time 6 http://secret.remote.test:8080/
    fi
    if [[ ''${1:-} == check-mounts ]]; then
      if [[ -f "$HOME/Downloads/host-dl" ]]; then
        echo "downloads=present"
        echo "from-sandbox" > "$HOME/Downloads/sandbox-dl"
      else
        echo "downloads=absent"
      fi
      if [[ -f /mnt/dyn-ro/ro-file ]]; then
        cat /mnt/dyn-ro/ro-file
        if (echo bad > /mnt/dyn-ro/ro-file) 2>/dev/null; then exit 1; fi
      fi
      if [[ -d /mnt/dyn-rw ]]; then
        echo "rw-written" > /mnt/dyn-rw/out
      fi
      exit 0
    fi
    ${pkgs.iproute2}/bin/ip -o link show | ${pkgs.gnugrep}/bin/grep -q 'wg-32\|ts-33\|ssh-' && echo 'vpn-if=present'
  '';
  remoteServices = pkgs.writeScript "remote-ssh-fixtures.py" ''
    #!${pkgs.python3}/bin/python3
    import http.server
    import socket
    import struct
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"via-ssh-remote\n"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *args):
            pass

    def build_dns_reply(query: bytes) -> bytes:
        txid = query[:2]
        # Walk QNAME from offset 12
        idx = 12
        while idx < len(query) and query[idx] != 0:
            idx += 1 + query[idx]
        qend = idx + 5  # null + QTYPE(2) + QCLASS(2)
        question = query[12:qend]
        header = txid + b"\x81\x80\x00\x01\x00\x01\x00\x00\x00\x00"
        # Pointer to offset 12, A record, IN class, TTL 60, RDLEN 4, 198.51.100.10
        answer = b"\xc0\x0c\x00\x01\x00\x01\x00\x00\x00\x3c\x00\x04\xc6\x33\x64\x0a"
        return header + question + answer

    def serve_tcp_dns():
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("198.51.100.10", 53))
        srv.listen(32)
        while True:
            conn, _ = srv.accept()
            def _handle(c):
                with c:
                    hdr = c.recv(2)
                    if len(hdr) != 2:
                        return
                    length = struct.unpack("!H", hdr)[0]
                    data = b""
                    while len(data) < length:
                        chunk = c.recv(length - len(data))
                        if not chunk:
                            return
                        data += chunk
                    reply = build_dns_reply(data)
                    c.sendall(struct.pack("!H", len(reply)) + reply)
            threading.Thread(target=_handle, args=(conn,), daemon=True).start()

    threading.Thread(target=serve_tcp_dns, daemon=True).start()
    http.server.ThreadingHTTPServer(("198.51.100.10", 8080), Handler).serve_forever()
  '';
in
pkgs.testers.runNixOSTest {
  name = "nslaunch-dynamic";
  nodes = {
    remote = { ... }: {
      services.openssh = {
        enable = true;
        settings = {
          AllowTcpForwarding = "yes";
          PasswordAuthentication = false;
        };
      };
      users.users.jumpuser = { isNormalUser = true; group = "users"; };
      networking.interfaces.lo.ipv4.addresses = [
        { address = "127.0.0.1"; prefixLength = 8; }
        { address = "198.51.100.10"; prefixLength = 32; }
      ];
      systemd.services.remote-fixtures = {
        wantedBy = [ "multi-user.target" ];
        after = [ "network.target" ];
        serviceConfig.ExecStart = "${remoteServices}";
      };
    };

    machine = { pkgs, ... }: {
      imports = [ ../modules/nixos/nslaunch.nix ];
      users.users.browser = { isNormalUser = true; group = "users"; };
      users.users.other = { isNormalUser = true; group = "users"; };
      environment.etc."wg-fixture/client" = { text = "${clientPrivate}\n"; mode = "0600"; };
      environment.systemPackages = [ pkgs.jq pkgs.iproute2 pkgs.openssh pkgs.curl pkgs.nftables ];

      smind.nslaunch.appCatalog.probe = {
        package = probeApp;
        name = "Probe";
        icon = "utilities-terminal-symbolic";
      };

      smind.nslaunch.profiles.staticbox = {
        user = "browser";
        slot = 1;
        trayColor = "#3584E4";
        wg = {
          privateKeyFile = "/etc/wg-fixture/client";
          address = "10.77.0.2/32";
          dns = "10.77.0.1";
          peerPublicKey = peerPublic;
          peerEndpoints = [ "192.0.2.2:51820" ];
          nordvpn = false;
        };
        apps.probe = {
          package = probeApp;
          name = "Probe";
          icon = "utilities-terminal-symbolic";
        };
      };

      smind.nslaunch.dynamic = {
        enable = true;
        users = [ "browser" ];
        slotRange = { min = 32; max = 40; };
        ts = {
          defaultExitNode = "office-exit";
        };
        wg = {
          privateKeyFile = "/etc/wg-fixture/client";
          address = "10.77.0.2/32";
          dns = "10.77.0.1";
          peerPublicKey = peerPublic;
          peerEndpoints = [ "192.0.2.2:51820" ];
          nordvpn = true;
        };
        ssh = {
          defaultDns = "1.1.1.1";
        };
      };
    };
  };

  testScript = ''
    start_all()
    remote.wait_for_unit("sshd.service")
    remote.wait_for_unit("remote-fixtures.service")
    machine.wait_for_unit("nslaunch-wg-staticbox.service")
    machine.wait_for_unit("nslaunch-dynamicd.service")

    # Enable lingering so browser has a real systemd --user instance for nslaunch-ssh@.service
    machine.succeed("loginctl enable-linger browser")
    machine.wait_until_succeeds("test -S /run/user/$(id -u browser)/bus")
    browser_uid = machine.succeed("id -u browser").strip()
    browser_rt = f"/run/user/{browser_uid}"

    run_browser = f"runuser -u browser -- env HOME=/home/browser XDG_RUNTIME_DIR={browser_rt} DBUS_SESSION_BUS_ADDRESS=unix:path={browser_rt}/bus "
    run_other = "runuser -u other -- env HOME=/home/other XDG_RUNTIME_DIR=/run/other-rt "
    machine.succeed("install -d -m 0700 -o other -g users /run/other-rt")

    # Set up passwordless test SSH key between browser@machine and jumpuser@remote
    machine.succeed(run_browser + "mkdir -p -m 0700 /home/browser/.ssh")
    machine.succeed(run_browser + "ssh-keygen -t ed25519 -N \"\" -f /home/browser/.ssh/id_ed25519")
    pubkey = machine.succeed("cat /home/browser/.ssh/id_ed25519.pub").strip()
    remote.succeed("install -d -m 0700 -o jumpuser -g users /home/jumpuser/.ssh")
    remote.succeed(f"printf '%s\n' '{pubkey}' > /home/jumpuser/.ssh/authorized_keys && chown jumpuser:users /home/jumpuser/.ssh/authorized_keys && chmod 0600 /home/jumpuser/.ssh/authorized_keys")
    machine.succeed(
        "cat > /home/browser/.ssh/config <<'EOF'\n"
        "Host jumpbox\n"
        "  HostName remote\n"
        "  User jumpuser\n"
        "  IdentityFile /home/browser/.ssh/id_ed25519\n"
        "EOF\n"
        "chown browser:users /home/browser/.ssh/config && chmod 0600 /home/browser/.ssh/config"
    )

    # Unauthorized user cannot create dynamic sandboxes
    machine.fail(run_other + "nsmaint dynamic create --name sneak --backend wg")

    # Cannot reuse declarative profile name
    machine.fail(run_browser + "nsmaint dynamic create --name staticbox --backend wg")

    # Create a dynamic WireGuard sandbox
    apps_json = '{"brave":{"enabled":true,"permissions":{"audio":false,"camera":false}},"probe":{"enabled":true,"permissions":{"audio":false,"camera":false}}}'
    machine.succeed(run_browser + f"nsmaint dynamic create --name dynwg --backend wg --color '#9141AC' --apps-json '{apps_json}'")

    # Verify namespace, enter-netns registry, XDG state, and .desktop files
    machine.succeed("test -e /run/netns/wg-dynwg")
    machine.succeed("stat -c '%U:%a' /run/nslaunch-dynamic/enter-netns.tsv | grep -qx root:644")
    machine.succeed("grep -Fx $'wg-dynwg\tbrowser' /run/nslaunch-dynamic/enter-netns.tsv")
    machine.succeed("test -f /home/browser/.config/nslaunch/sandboxes.json")
    machine.succeed("test -f /home/browser/.local/share/applications/nslaunch-dyn-wg-dynwg-probe.desktop")
    machine.succeed("test -f /home/browser/.local/share/applications/nslaunch-dyn-wg-dynwg-brave.desktop")

    # Verify desktop-profiles distinguishes declarative vs dynamic
    profiles = machine.succeed(run_browser + "nsmaint desktop-profiles")
    machine.succeed(f"jq -e 'map(select(.name==\"staticbox\" and .source==\"declarative\")) | length == 1' <<< '{profiles}'")
    machine.succeed(f"jq -e 'map(select(.name==\"dynwg\" and .source==\"dynamic\" and .trayColor==\"#9141AC\")) | length == 1' <<< '{profiles}'")

    # Run catalog app inside the dynamic sandbox and verify isolation & env (missing host ~/Downloads skips cleanly)
    out = machine.succeed(run_browser + "nslaunch wg dynwg probe")
    assert "profile=dynwg" in out, out
    assert "backend=wg" in out, out
    assert "home=/home/sandbox" in out, out
    assert "vpn-if=present" in out, out
    machine.succeed("test -f /home/browser/.local/share/nslaunch/profiles/dynwg/home/probe-ran")

    # Verify ~/Downloads is shared RW by default in both declarative and dynamic sandboxes, and can be toggled off alongside custom RO/RW mounts
    machine.succeed(run_browser + "sh -c 'mkdir -m 0700 -p ~/Downloads ~/dyn-ro ~/dyn-rw && echo dl-ok > ~/Downloads/host-dl && echo ro-ok > ~/dyn-ro/ro-file'")
    assert "downloads=present" in machine.succeed(run_browser + "nslaunch wg staticbox probe check-mounts")
    machine.succeed("grep -Fx from-sandbox /home/browser/Downloads/sandbox-dl && rm /home/browser/Downloads/sandbox-dl")
    assert "downloads=present" in machine.succeed(run_browser + "nslaunch wg dynwg probe check-mounts")
    machine.succeed("grep -Fx from-sandbox /home/browser/Downloads/sandbox-dl && rm /home/browser/Downloads/sandbox-dl")
    mounts_json = '{"readOnly":[{"source":"/home/browser/dyn-ro","target":"/mnt/dyn-ro"}],"readWrite":[{"source":"/home/browser/dyn-rw","target":"/mnt/dyn-rw"}]}'
    machine.succeed(run_browser + f"nsmaint dynamic update --name dynwg --no-share-downloads --mounts-json '{mounts_json}'")
    mount_out = machine.succeed(run_browser + "nslaunch wg dynwg probe check-mounts")
    assert "downloads=absent" in mount_out and "ro-ok" in mount_out, mount_out
    machine.succeed("grep -Fx rw-written /home/browser/dyn-rw/out")
    machine.fail("test -e /home/browser/Downloads/sandbox-dl")

    # Another user cannot enter browser's dynamic namespace via enter-netns
    machine.fail("runuser -u other -- /run/wrappers/bin/nslaunch-enter-netns wg-dynwg /bin/sh -c true")

    # Update colour dynamically
    machine.succeed(run_browser + "nsmaint dynamic update --name dynwg --color '#E66100'")
    profiles = machine.succeed(run_browser + "nsmaint desktop-profiles")
    machine.succeed(f"jq -e 'map(select(.name==\"dynwg\" and .trayColor==\"#E66100\")) | length == 1' <<< '{profiles}'")

    # Create a dynamic Tailscale sandbox and verify its daemon + netns start
    machine.succeed(run_browser + f"nsmaint dynamic create --name dynts --backend ts --color '#26A269' --apps-json '{apps_json}'")
    machine.succeed("test -e /run/netns/ts-dynts")
    machine.succeed("systemctl is-active nslaunch-dyn-tailscaled@dynts.service")
    ts_status = machine.succeed(run_browser + "nsmaint ts dynts desktop status")
    machine.succeed(f"jq -e '.status.state != null' <<< '{ts_status}'")

    # --- Dynamic SSH Proxy sandbox end-to-end test ---
    ssh_hosts = machine.succeed(run_browser + "nsmaint ssh-hosts")
    machine.succeed(f"jq -e '.hosts | map(select(.alias==\"jumpbox\")) | length == 1' <<< '{ssh_hosts}'")

    machine.succeed(run_browser + f"nsmaint dynamic create --name dynssh --backend ssh --ssh-host jumpbox --ssh-dns 198.51.100.10 --color '#3584E4' --apps-json '{apps_json}'")
    machine.succeed("test -e /run/netns/ssh-dynssh")

    # Without known_hosts, SSH tunnel should report HostKeyUnknown
    machine.wait_until_succeeds(
        run_browser + "nsmaint ssh dynssh desktop status | jq -e '.status.state == \"HostKeyUnknown\"'"
    )

    # Inspect host key fingerprint, then trust and verify live transition to Connected
    inspected = machine.succeed(run_browser + "nsmaint ssh dynssh desktop inspect-host-key")
    machine.succeed(f"jq -e '.fingerprints | length > 0' <<< '{inspected}'")
    machine.succeed(run_browser + "nsmaint ssh dynssh desktop trust-host-key")
    machine.wait_until_succeeds(
        run_browser + "nsmaint ssh dynssh desktop status | jq -e '.status.state == \"Connected\"'"
    )

    # Real DNS (UDP/53 -> 127.0.0.53 -> TCP/53 over SSH SOCKS5 -> remote:53) + TCP over TUN -> tun2socks -> remote:8080
    fetched = machine.succeed(run_browser + "nslaunch ssh dynssh probe curl-remote")
    assert "via-ssh-remote" in fetched, fetched

    # Another local user is blocked from browser's local SOCKS5 port by host nftables skuid guard
    ssh_port = machine.succeed(run_browser + "nsmaint dynamic list | jq -r '.sandboxes[] | select(.name==\"dynssh\") | 42000 + .slot'").strip()
    machine.succeed(f"nft list table inet nslaunch_ssh_host | grep -q 'tcp dport {ssh_port}'")
    machine.fail(f"runuser -u other -- curl -fsS --max-time 2 socks5h://127.0.0.1:{ssh_port}/ http://198.51.100.10:8080/")

    # Simulate dropped SSH connection on remote and verify automatic reconnect
    remote.succeed("pkill -u jumpuser sshd || true")
    machine.wait_until_succeeds(
        run_browser + "nsmaint ssh dynssh desktop status | jq -e '.status.state == \"Connected\"'"
    )
    fetched2 = machine.succeed(run_browser + "nslaunch ssh dynssh probe curl-remote")
    assert "via-ssh-remote" in fetched2, fetched2

    # Disconnect leaves sandbox fail-closed; connect restores traffic
    machine.succeed(run_browser + "nsmaint ssh dynssh desktop disconnect")
    machine.fail(run_browser + "nslaunch ssh dynssh probe curl-remote")
    machine.succeed(run_browser + "nsmaint ssh dynssh desktop connect")
    machine.wait_until_succeeds(
        run_browser + "nsmaint ssh dynssh desktop status | jq -e '.status.state == \"Connected\"'"
    )
    assert "via-ssh-remote" in machine.succeed(run_browser + "nslaunch ssh dynssh probe curl-remote")

    # Restart dynamicd and verify persistence/reconciliation across all 3 dynamic backends
    machine.succeed("systemctl restart nslaunch-dynamicd.service")
    machine.wait_for_unit("nslaunch-dynamicd.service")
    machine.succeed("test -e /run/netns/wg-dynwg")
    machine.succeed("test -e /run/netns/ts-dynts")
    machine.succeed("test -e /run/netns/ssh-dynssh")

    # Destroy all three dynamic sandboxes
    machine.succeed(run_browser + "nsmaint dynamic destroy --name dynwg --delete-data")
    machine.fail("test -e /run/netns/wg-dynwg")
    machine.fail("test -e /home/browser/.local/share/nslaunch/profiles/dynwg")
    machine.fail("test -e /home/browser/.local/share/applications/nslaunch-dyn-wg-dynwg-probe.desktop")
    machine.fail("grep -F wg-dynwg /run/nslaunch-dynamic/enter-netns.tsv")

    machine.succeed(run_browser + "nsmaint dynamic destroy --name dynts")
    machine.fail("test -e /run/netns/ts-dynts")
    machine.fail("systemctl is-active nslaunch-dyn-tailscaled@dynts.service")

    machine.succeed(run_browser + "nsmaint dynamic destroy --name dynssh --delete-data")
    machine.fail("test -e /run/netns/ssh-dynssh")
    machine.fail(run_browser + "systemctl --user is-active nslaunch-ssh@dynssh.service")
    machine.fail("nft list table inet nslaunch_ssh_host")

    # Verify nslaunch-manager builds and has valid GTK4/Adw bindings
    machine.succeed("nslaunch-manager --help | grep -q -- '--sandbox'")
  '';
}
