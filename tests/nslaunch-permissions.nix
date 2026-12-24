{ pkgs }:

let
  owner = "desktop";
  runtime = "/run/user/1000";
  shared = "/home/${owner}/Downloads/nslaunch";
  home = "/home/${owner}/.local/share/nslaunch/profiles/work/home";
  hostDir = "/home/${owner}/host-files";
  readOnly = "${hostDir}/read only";
  readWrite = "${hostDir}/read write";
  appConfig = "${hostDir}/app-config";
  invocationInput = "${hostDir}/per-run input";
  invocationOutput = "${hostDir}/per-run output";
  project = "${hostDir}/working directory";
  audio = pkgs.lib.getExe' pkgs.pulseaudio "pactl";
  camera = pkgs.writeText "check-camera.py" ''
    import fcntl

    with open("/dev/video8", "r+b", buffering=0) as device:
        capability = fcntl.ioctl(device.fileno(), 0x80685600, bytes(104))
    assert capability[16:48].split(b"\0", 1)[0] == b"nslaunch-test-camera", capability
  '';
  grep = pkgs.lib.getExe' pkgs.gnugrep "grep";
  linkScript = pkgs.writeShellScriptBin "slack-link-fixture" ''
    set -eu
    destination=""
    for arg; do destination=$arg; done
    if [[ $destination == network-check ]]; then
      exec ${pkgs.lib.getExe networkProbe} "$@"
    fi
    if [[ -n ''${DBUS_SESSION_BUS_ADDRESS:-} ]]; then
      test "$DBUS_SESSION_BUS_ADDRESS" = "unix:path=$XDG_RUNTIME_DIR/portal.sock"
      test -S "$XDG_RUNTIME_DIR/portal.sock"
      test ! -e "$XDG_RUNTIME_DIR/nslaunch-link.sock"
    else
      test -S "$XDG_RUNTIME_DIR/nslaunch-link.sock"
    fi
    read -r zone < '/mnt/read only/country'
    test "$zone" = 'fixture readonly'
    case "$destination" in
      sign-in)
        if xdg-open 'https://slack.com.invalid/signin'; then exit 1; fi
        if xdg-open 'file:///etc/passwd'; then exit 1; fi
        if xdg-open 'slack://open'; then exit 1; fi
        xdg-open 'https://app.slack.com/signin?code=fixture'
        for attempt in 1 2 3 4 5; do
          if test -s "$HOME/callback"; then exit 0; fi
          sleep 1
        done
        exit 1
        ;;
      zoom-sign-in)
        if xdg-open 'http://'; then exit 1; fi
        if xdg-open 'https://zoom.us.invalid/signin'; then exit 1; fi
        if xdg-open 'zoommtg://zoom.us/google'; then exit 1; fi
        xdg-open 'https://google.zoom.us/client_google_signin?code=fixture'
        for attempt in 1 2 3 4 5; do
          if test -s "$HOME/zoom-callback"; then exit 0; fi
          sleep 1
        done
        exit 1
        ;;
      'https://app.slack.com/signin?code=fixture')
        test ! -e /run/dbus/system_bus_socket
        test -z "''${NSLAUNCH_LINK_URI:-}"
        if xdg-open 'https://slack.com/signin'; then exit 1; fi
        xdg-open 'slack://open?code=fixture'
        ;;
      'https://google.zoom.us/client_google_signin?code=fixture')
        test ! -e /run/dbus/system_bus_socket
        test -z "''${NSLAUNCH_LINK_URI:-}"
        if xdg-open 'https://zoom.us/signin'; then exit 1; fi
        xdg-open 'zoommtg://zoom.us/google?code=fixture'
        ;;
      'slack://open?code=fixture')
        test -z "''${NSLAUNCH_LINK_URI:-}"
        echo 'same sandbox callback' > "$HOME/callback"
        ;;
      'zoommtg://zoom.us/google?code=fixture')
        test -z "''${NSLAUNCH_LINK_URI:-}"
        echo 'same sandbox zoom callback' > "$HOME/zoom-callback"
        ;;
      *) exit 2 ;;
    esac
  '';
  probe = pkgs.writeShellScriptBin "permission-probe" ''
    set -eu
    test ! -e "$XDG_RUNTIME_DIR/bus"
    test ! -e /dev/snd
    test -z "''${DBUS_SESSION_BUS_ADDRESS:-}"
    ${grep} -Fx 'fixture readonly' '/mnt/read only/country'
    test ! -e '${hostDir}/host-only'
    if (printf '%s\n' changed > '/mnt/read only/country'); then exit 1; fi
    printf '%s\n' 'written in sandbox' > '/mnt/read write/marker'
    if [[ $1 == granted ]]; then
      ${grep} -Fx 'only for this app' /mnt/app-config
      if (printf '%s\n' unexpected > /mnt/app-config); then exit 1; fi
      test -S "$XDG_RUNTIME_DIR/pulse/native"
      test "$PULSE_SERVER" = "unix:$XDG_RUNTIME_DIR/pulse/native"
      ${audio} list short sources | ${grep} -F nslaunch_probe.monitor
      timeout 8s ${pkgs.bash}/bin/bash -c '${pkgs.lib.getExe' pkgs.pulseaudio "parec"} --device=nslaunch_probe.monitor --raw 2>/dev/null | head -c 1024 | wc -c' | ${grep} -Fx 1024
      test -c /dev/video8
      test ! -e /dev/video9
      ${pkgs.lib.getExe pkgs.python3} ${camera}
      ${grep} -Fx 'shared content' "$HOME/Downloads/shared-file"
      test ! -e "$HOME/Downloads/private-file"
      echo 'app download' > "$HOME/Downloads/from-app"
    else
      ! command -v xdg-open
      test ! -e /mnt/app-config
      test ! -e "$XDG_RUNTIME_DIR/pulse/native"
      test -z "''${PULSE_SERVER:-}"
      test ! -e /dev/video8
      test ! -e "$HOME/Downloads/shared-file"
    fi
  '';
  networkProbe = pkgs.writeShellScriptBin "network-only-probe" ''
    set -eu
    test "$HOME" = /home/${owner}
    read -r host < '${hostDir}/host-only'
    test "$host" = 'host data'
    printf '%s\n' namespaced > '${hostDir}/network-only-written'
    test "$(stat -Lc %i /proc/self/ns/net)" = "$NSLAUNCH_EXPECTED_NETNS"
    ${grep} -Fx 'nameserver 10.77.0.1' /etc/resolv.conf >&2
    if [[ ''${1:-} == watch ]]; then
      exec sleep 60
    fi
    for arg; do
      case "$arg" in
        --user-data-dir=*) printf '%s\n' "''${arg#*=}" ;;
      esac
    done
  '';
  cliProbe = pkgs.writeShellScriptBin "invocation-probe" ''
    set -eu
    if [[ $1 == host ]]; then
      exec ${pkgs.lib.getExe networkProbe} "$@"
    fi
    test "$HOME" = /home/sandbox
    test ! -e '${hostDir}/host-only'
    case "$1" in
      mounts)
        ${grep} -Fx 'fixture readonly' '/mnt/read only/country'
        ${grep} -Fx 'per-run input' '/mnt/once input'
        if (printf '%s\n' unexpected > '/mnt/once input'); then exit 1; fi
        printf '%s\n' 'per-run output' > '/mnt/once output/result'
        ;;
      cwd)
        test "$(pwd -P)" = /mnt/cwd
        test "$2" = --unsandboxed
        ${grep} -Fx 'project input' ./input
        printf '%s\n' 'project output' > ./output
        ;;
      default)
        test "$(pwd -P)" = "$HOME"
        test ! -e /mnt/cwd
        test ! -e '/mnt/once input'
        test ! -e '/mnt/once output'
        ;;
      *) exit 2 ;;
    esac
  '';
in
pkgs.testers.runNixOSTest {
  name = "nslaunch-permissions";
  requiredFeatures.kvm = false;
  qemu.forceAccel = false;

  nodes.machine = { config, ... }: {
    imports = [ ../modules/nixos/nslaunch.nix ];
    users.users.${owner} = { isNormalUser = true; uid = 1000; };
    services.pipewire = { enable = true; pulse.enable = true; };
    boot.extraModulePackages = [ config.boot.kernelPackages.v4l2loopback ];
    boot.kernelModules = [ "v4l2loopback" ];
    boot.extraModprobeConfig = ''
      options v4l2loopback video_nr=8 card_label=nslaunch-test-camera exclusive_caps=0
    '';
    services.udev.extraRules = ''
      SUBSYSTEM=="video4linux", KERNEL=="video8", OWNER:="${owner}", MODE:="0600"
    '';
    environment.etc."wg-fixture/client" = {
      # Synthetic key for the VM, not a deployed credential.
      text = "qHtVYdqnMXIejokV/Lw0FasWvR71gicY5PI7olFsXkU=";
      mode = "0400";
    };
    smind.nslaunch.profiles.hostfs = {
      user = owner;
      slot = 2;
      unconfined = true;
      wg = config.smind.nslaunch.profiles.work.wg;
      brave.package = networkProbe;
      apps.probe = {
        package = networkProbe;
        name = "Network-only probe";
        icon = "utilities-terminal";
        legacyConfigDir = "Existing";
      };
    };
    smind.nslaunch.profiles.work = {
      user = owner;
      slot = 1;
      shareDownloads = false;
      wg = {
        privateKeyFile = "/etc/wg-fixture/client";
        address = "10.77.0.2/32";
        dns = "10.77.0.1";
        peerPublicKey = "IB78CifYS1Q1KQOjV1BfvPObTZvJNSW/RbRU5bforg8=";
        peerEndpoints = [ "127.0.0.1:51820" ];
      };
      mounts = {
        readOnly = [ { source = readOnly; target = "/mnt/read only"; } ];
        readWrite = [ { source = readWrite; target = "/mnt/read write"; } ];
      };
      brave.package = linkScript;
      apps = {
        granted = {
          package = probe;
          name = "Granted";
          icon = "utilities-terminal";
          permissions = { audio = true; camera = true; downloads = shared; };
          mounts.readOnly = [ { source = appConfig; target = "/mnt/app-config"; } ];
        };
        denied = { package = probe; name = "Denied"; icon = "utilities-terminal"; };
        invocation = { package = cliProbe; name = "Invocation probe"; icon = "utilities-terminal"; };
        slack = { package = linkScript; name = "Slack"; icon = "utilities-terminal"; browserSignIn = "slack"; };
        zoom = { package = linkScript; name = "Zoom"; icon = "utilities-terminal"; browserSignIn = "zoom"; };
      };
    };
  };

  # Exercise the actual launcher, device grants and same-profile link round trip.
  testScript = ''
    import os
    import shlex

    machine.start()
    machine.wait_for_unit("nslaunch-wg-work.service")
    machine.wait_for_unit("nslaunch-wg-hostfs.service")
    machine.succeed("loginctl enable-linger ${owner}")
    machine.wait_until_succeeds("test -S ${runtime}/pulse/native")
    machine.wait_until_succeeds("test -c /dev/video8 && test $(stat -c %u /dev/video8) = 1000")
    machine.succeed("ln -s /dev/video8 /dev/video9")
    user = "runuser -u ${owner} -- env XDG_RUNTIME_DIR=${runtime} "
    machine.succeed(user + "${audio} load-module module-null-sink sink_name=nslaunch_probe")
    machine.succeed(user + "sh -c 'mkdir -p ${shared} \"${readOnly}\" \"${readWrite}\" \"$HOME/.config/Existing\"; "
        "echo shared content >${shared}/shared-file; echo private >$(dirname ${shared})/private-file; "
        "echo fixture readonly >\"${readOnly}/country\"; echo host data >${hostDir}/host-only; "
        "echo only for this app >${appConfig}'")
    machine.succeed(user + "nslaunch wg work granted granted")
    machine.succeed("grep -Fx 'app download' ${shared}/from-app")
    machine.succeed("grep -Fx 'written in sandbox' '${readWrite}/marker'")
    machine.succeed("grep -Fx 'fixture readonly' '${readOnly}/country'")
    machine.fail("test -e ${home}/Downloads/from-app")
    machine.succeed(user + "nslaunch wg work denied denied")
    machine.succeed(user + "sh -c " + shlex.quote(
        'mkdir -p "${invocationOutput}" "${project}"; '
        'echo per-run input > "${invocationInput}"; echo project input > "${project}/input"'))
    mounts = "--ro-mount '${invocationInput}' '/mnt/once input' --rw-mount '${invocationOutput}' '/mnt/once output' "
    machine.succeed(user + "nslaunch " + mounts + "wg work invocation mounts")
    machine.succeed("grep -Fx 'per-run output' '${invocationOutput}/result'")
    machine.succeed("grep -Fx 'per-run input' '${invocationInput}'")
    machine.succeed("cd '${project}' && " + user + "nslaunch --mount-cwd wg work invocation cwd --unsandboxed")
    machine.succeed("grep -Fx 'project output' '${project}/output'")
    machine.succeed(user + "nslaunch wg work invocation default")
    machine.fail(user + "nslaunch " + mounts + "wg work true")
    machine.fail(user + "nslaunch --ro-mount '${invocationInput}' '/mnt/read only/nested' wg work invocation default")
    machine.fail(user + "nslaunch --mount-cwd --rw-mount '${invocationOutput}' /mnt/cwd wg work invocation default")

    work_env = user + "NSLAUNCH_EXPECTED_NETNS=" + machine.succeed("stat -Lc %i /run/netns/wg-work").strip()
    override = work_env + " nslaunch --unsandboxed wg work "
    machine.fail(work_env + " nslaunch --unsandboxed --mount-cwd wg work invocation host")
    machine.succeed(override + "invocation host")
    machine.succeed("grep -Fx namespaced ${hostDir}/network-only-written")
    work_browser = machine.succeed(override + "brave network-check").splitlines()[-1]
    assert work_browser != "/home/${owner}/.config/BraveSoftware/Brave-Browser", work_browser
    machine.succeed("test -d " + shlex.quote(work_browser))
    machine.succeed(user + "nslaunch wg work invocation default")
    for flags in ("", "--portal-urls "):
        machine.succeed(user + "rm -f ${home}/callback ${home}/zoom-callback")
        machine.succeed(user + "nslaunch " + flags + "wg work slack sign-in")
        machine.succeed("grep -Fx 'same sandbox callback' ${home}/callback")
        machine.succeed(user + "nslaunch " + flags + "wg work zoom zoom-sign-in")
        machine.succeed("grep -Fx 'same sandbox zoom callback' ${home}/zoom-callback")
        machine.wait_until_succeeds("test -z \"$(find ${runtime} -maxdepth 1 -name 'nslaunch-link-*' -o -name 'nslaunch-portal-*')\"")
    inode = machine.succeed("stat -Lc %i /run/netns/wg-hostfs").strip()
    host_env = user + "NSLAUNCH_EXPECTED_NETNS=" + inode
    host = host_env + " nslaunch wg hostfs "
    machine.fail(host_env + " nslaunch --mount-cwd wg hostfs probe check")
    machine.succeed(host + "probe check")
    machine.succeed("grep -Fx namespaced ${hostDir}/network-only-written")
    browser_profile = machine.succeed(host + "brave").splitlines()[-1]
    assert os.path.isabs(browser_profile), browser_profile
    assert browser_profile not in (work_browser, "/home/${owner}/.config/BraveSoftware/Brave-Browser"), browser_profile
    machine.succeed("test -d " + shlex.quote(browser_profile))
    machine.fail("test -e /home/${owner}/.local/share/nslaunch/profiles/hostfs/home")
    machine.succeed("systemd-run --unit=network-only-probe --setenv=PATH=/run/current-system/sw/bin " + host + "probe watch")
    machine.wait_until_succeeds(user + "nsmaint desktop-apps | grep -F '\"app\": \"Network-only probe\"'")
    machine.succeed("systemctl stop network-only-probe.service nslaunch-wg-hostfs.service")
    machine.succeed("mv ${hostDir}/network-only-written ${hostDir}/first-write")
    machine.fail(host + "probe check")
    machine.succeed("systemctl stop nslaunch-wg-work.service")
    machine.fail(override + "invocation host")
    machine.fail("test -e ${hostDir}/network-only-written")
  '';
}
