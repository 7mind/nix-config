{ pkgs }:

let
  owner = "desktop";
  runtime = "/run/user/1000";
  shared = "/home/${owner}/Downloads/nslaunch";
  home = "/home/${owner}/.local/share/nslaunch/profiles/work/home";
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
    test -z "''${DBUS_SESSION_BUS_ADDRESS:-}"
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
      'https://app.slack.com/signin?code=fixture')
        test ! -e /run/dbus/system_bus_socket
        test -z "''${NSLAUNCH_LINK_URI:-}"
        if xdg-open 'https://slack.com/signin'; then exit 1; fi
        xdg-open 'slack://open?code=fixture'
        ;;
      'slack://open?code=fixture')
        test -z "''${NSLAUNCH_LINK_URI:-}"
        echo 'same sandbox callback' > "$HOME/callback"
        ;;
      *) exit 2 ;;
    esac
  '';
  probe = pkgs.writeShellScriptBin "permission-probe" ''
    set -eu
    test ! -e "$XDG_RUNTIME_DIR/bus"
    test ! -e /dev/snd
    test -z "''${DBUS_SESSION_BUS_ADDRESS:-}"
    if [[ $1 == granted ]]; then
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
      test ! -e "$XDG_RUNTIME_DIR/pulse/native"
      test -z "''${PULSE_SERVER:-}"
      test ! -e /dev/video8
      test ! -e "$HOME/Downloads/shared-file"
    fi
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
    smind.nslaunch.profiles.work = {
      user = owner;
      slot = 1;
      wg = {
        privateKeyFile = "/etc/wg-fixture/client";
        address = "10.77.0.2/32";
        dns = "10.77.0.1";
        peerPublicKey = "IB78CifYS1Q1KQOjV1BfvPObTZvJNSW/RbRU5bforg8=";
        peerEndpoints = [ "127.0.0.1:51820" ];
      };
      brave.package = linkScript;
      apps = {
        granted = {
          package = probe;
          name = "Granted";
          icon = "utilities-terminal";
          permissions = { audio = true; camera = true; downloads = shared; };
        };
        denied = { package = probe; name = "Denied"; icon = "utilities-terminal"; };
        slack = { package = linkScript; name = "Slack"; icon = "utilities-terminal"; slackSignIn = true; };
      };
    };
  };

  # Exercise the actual launcher, device grants and same-profile link round trip.
  testScript = ''
    machine.start()
    machine.wait_for_unit("nslaunch-wg-work.service")
    machine.succeed("loginctl enable-linger ${owner}")
    machine.wait_until_succeeds("test -S ${runtime}/pulse/native")
    machine.wait_until_succeeds("test -c /dev/video8 && test $(stat -c %u /dev/video8) = 1000")
    machine.succeed("ln -s /dev/video8 /dev/video9")
    user = "runuser -u ${owner} -- env XDG_RUNTIME_DIR=${runtime} "
    machine.succeed(user + "${audio} load-module module-null-sink sink_name=nslaunch_probe")
    machine.succeed(user + "sh -c 'mkdir -p ${shared}; echo shared content >${shared}/shared-file; echo private >$(dirname ${shared})/private-file'")
    machine.succeed(user + "nslaunch wg work granted granted")
    machine.succeed("grep -Fx 'app download' ${shared}/from-app")
    machine.fail("test -e ${home}/Downloads/from-app")
    machine.succeed(user + "nslaunch wg work denied denied")
    machine.succeed(user + "nslaunch wg work slack sign-in")
    machine.succeed("grep -Fx 'same sandbox callback' ${home}/callback")
    machine.wait_until_succeeds("test -z \"$(find ${runtime} -maxdepth 1 -name 'nslaunch-link-*' -print)\"")
  '';
}
