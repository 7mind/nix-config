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
    ${pkgs.iproute2}/bin/ip -o link show | ${pkgs.gnugrep}/bin/grep -q 'wg-32\|ts-33' && echo 'vpn-if=present'
  '';
in
pkgs.testers.runNixOSTest {
  name = "nslaunch-dynamic";
  nodes.machine = { pkgs, ... }: {
    imports = [ ../modules/nixos/nslaunch.nix ];
    users.users.browser = { isNormalUser = true; group = "users"; };
    users.users.other = { isNormalUser = true; group = "users"; };
    environment.etc."wg-fixture/client" = { text = "${clientPrivate}\n"; mode = "0600"; };
    environment.systemPackages = [ pkgs.jq pkgs.iproute2 ];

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
    };
  };

  testScript = ''
    machine.wait_for_unit("nslaunch-wg-staticbox.service")
    machine.wait_for_unit("nslaunch-dynamicd.service")

    run_browser = "runuser -u browser -- env HOME=/home/browser XDG_RUNTIME_DIR=/run/browser-rt "
    run_other = "runuser -u other -- env HOME=/home/other XDG_RUNTIME_DIR=/run/other-rt "
    machine.succeed("install -d -m 0700 -o browser -g users /run/browser-rt")
    machine.succeed("install -d -m 0700 -o other -g users /run/other-rt")

    # Unauthorized user cannot create dynamic sandboxes
    machine.fail(run_other + "nsmaint dynamic create --name sneak --backend wg")

    # Cannot reuse declarative profile name
    machine.fail(run_browser + "nsmaint dynamic create --name staticbox --backend wg")

    # Create a dynamic WireGuard sandbox
    apps_json = '{"brave":{"enabled":true,"permissions":{"audio":false,"camera":false,"downloads":null}},"probe":{"enabled":true,"permissions":{"audio":false,"camera":false,"downloads":null}}}'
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

    # Run catalog app inside the dynamic sandbox and verify isolation & env
    out = machine.succeed(run_browser + "nslaunch wg dynwg probe")
    assert "profile=dynwg" in out, out
    assert "backend=wg" in out, out
    assert "home=/home/sandbox" in out, out
    assert "vpn-if=present" in out, out
    machine.succeed("test -f /home/browser/.local/share/nslaunch/profiles/dynwg/home/probe-ran")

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

    # Restart dynamicd and verify persistence/reconciliation
    machine.succeed("systemctl restart nslaunch-dynamicd.service")
    machine.wait_for_unit("nslaunch-dynamicd.service")
    machine.succeed("test -e /run/netns/wg-dynwg")
    machine.succeed("test -e /run/netns/ts-dynts")

    # Destroy both dynamic sandboxes (one with --delete-data, one without)
    machine.succeed(run_browser + "nsmaint dynamic destroy --name dynwg --delete-data")
    machine.fail("test -e /run/netns/wg-dynwg")
    machine.fail("test -e /home/browser/.local/share/nslaunch/profiles/dynwg")
    machine.fail("test -e /home/browser/.local/share/applications/nslaunch-dyn-wg-dynwg-probe.desktop")
    machine.fail("grep -F wg-dynwg /run/nslaunch-dynamic/enter-netns.tsv")

    machine.succeed(run_browser + "nsmaint dynamic destroy --name dynts")
    machine.fail("test -e /run/netns/ts-dynts")
    machine.fail("systemctl is-active nslaunch-dyn-tailscaled@dynts.service")

    # Verify nslaunch-manager builds and has valid GTK4/Adw bindings
    machine.succeed("nslaunch-manager --help | grep -q -- '--sandbox'")
  '';
}
