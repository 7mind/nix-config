{ config, lib, pkgs, layout, profile }:

let
  cfg = profile.ts;
  inherit (layout) namespace namespaceService tunnelInterface instance port legacy profileName;
  daemon = "tailscaled-${instance}";
  state = "tailscale-${instance}";
  enrollService = "${state}-enroll";
  exitNodeService = "${state}-exit-node";
  statePath = "/var/lib/${state}";
  socketPath = "/run/${state}/tailscaled.sock";
  control = "nslaunch-control-${namespace}";
  controlPath = "/run/nslaunch-control/${namespace}.sock";
  controlLock = "/run/${state}/nsmaint.lock";
  controlScript = ../../pkg/nslaunch/tailscale-control.py;
  hostname = "${config.networking.hostName}-${if legacy then "brave" else profileName}";
  enroll = pkgs.writeShellApplication {
    name = enrollService;
    runtimeInputs = [ pkgs.tailscale pkgs.jq pkgs.coreutils ];
    text = ''
      socket=${lib.escapeShellArg socketPath}
      key_file=${lib.escapeShellArg cfg.authKeyFile}
      backend_state=""
      for _ in $(seq 60); do
        if [[ -S $socket ]]; then
          if status_json=$(tailscale --socket="$socket" status --json 2>/dev/null); then
            backend_state=$(jq -r '.BackendState // empty' <<< "$status_json" || true)
            if [[ -n $backend_state && $backend_state != NoState ]]; then
              break
            fi
          fi
        fi
        sleep 0.5
      done
      if [[ ! -S $socket ]]; then
        echo "The namespaced Tailscale daemon socket $socket did not appear." >&2
        exit 1
      fi
      if [[ -z $backend_state || $backend_state == NoState ]]; then
        echo "The namespaced Tailscale daemon did not leave NoState in time." >&2
        exit 1
      fi
      if [[ $backend_state == Running || $backend_state == Stopped || $backend_state == Starting ]]; then
        exit 0
      fi
      if [[ ! -r $key_file ]]; then
        echo "The namespaced Tailscale client is not enrolled (state: $backend_state) and the auth key file $key_file is not readable." >&2
        exit 1
      fi
      # Only the key's path reaches the command line.
      tailscale --socket="$socket" up --auth-key="file:$key_file" \
        --hostname=${lib.escapeShellArg hostname} --accept-dns
    '';
  };
  exitNode = pkgs.writeShellApplication {
    name = exitNodeService;
    runtimeInputs = [ pkgs.tailscale pkgs.jq pkgs.util-linux ];
    text = ''
      socket=${lib.escapeShellArg socketPath}
      if [[ ! -S $socket ]]; then
        echo "The namespaced Tailscale daemon socket $socket is not available." >&2
        exit 75
      fi
      exec 9>>${lib.escapeShellArg controlLock}
      flock -w 10 9
      backend_state=$(tailscale --socket="$socket" status --json | jq -r .BackendState)
      if [[ $backend_state != Running ]]; then
        echo "The namespaced Tailscale client is not connected." >&2
        exit 75
      fi
      if [[ $# == 0 ]]; then
        prefs=$(tailscale --socket="$socket" debug prefs)
        selection=$(jq -er '[.ExitNodeID, .ExitNodeIP, .AutoExitNode] | map(select(. != null and . != "")) | length' <<< "$prefs")
        if [[ $selection != 0 ]]; then exit 0; fi
      elif [[ $# != 1 || $1 != --force ]]; then
        echo 'Unexpected arguments to exit reconciliation' >&2
        exit 2
      fi
      tailscale --socket="$socket" set --exit-node=${lib.escapeShellArg cfg.exitNode} --accept-dns=true
    '';
  };
in
{
  inherit daemon;
  desktopControl = ''
    exec ${lib.getExe pkgs.python3} ${controlScript} request ${lib.escapeShellArg controlPath} "$@"
  '';
  maintenance = ''
    case "$1" in
      enroll|apply-exit)
        if [[ $# != 1 ]]; then echo "This operation takes no arguments" >&2; exit 2; fi
        if [[ $1 == enroll ]]; then
          exec systemctl start ${enrollService}.service
        fi
        exec ${lib.getExe exitNode} --force
        ;;
      login)
        shift
        exec ${lib.getExe pkgs.tailscale} --socket=${lib.escapeShellArg socketPath} up \
          --hostname=${lib.escapeShellArg hostname} --accept-dns "$@"
        ;;
      *) exec ${lib.getExe pkgs.tailscale} --socket=${lib.escapeShellArg socketPath} "$@" ;;
    esac
  '';
  namespaceConfig = import ./nslaunch-namespace.nix {
    inherit pkgs layout daemon;
    bootstrapName = state;
    resolver = "100.100.100.100";
    bootstrapResolver = "1.1.1.1";
    transportMark = null;
  };
  config.systemd = {
    sockets.${control} = {
      wantedBy = [ "sockets.target" ];
      socketConfig = {
        ListenStream = controlPath;
        Accept = true;
        DirectoryMode = "0755";
        SocketMode = "0600";
        SocketUser = profile.user;
        MaxConnections = 4;
        RemoveOnStop = true;
      };
    };
    services."${control}@" = {
      serviceConfig = {
        Type = "exec";
        StandardInput = "socket";
        StandardOutput = "journal";
        ExecStart = lib.escapeShellArgs [ (lib.getExe pkgs.python3) "${controlScript}" "serve"
          (lib.getExe pkgs.tailscale) socketPath profile.user cfg.exitNode controlLock ];
        RuntimeMaxSec = "40s";
        CapabilityBoundingSet = "";
        NoNewPrivileges = true;
        ProtectHome = true;
        ProtectSystem = "strict";
        ReadWritePaths = [ "-/run/${state}" ];
        PrivateTmp = true;
        RestrictAddressFamilies = [ "AF_UNIX" ];
      };
    };
    services.${daemon} = {
      description = "Tailscale daemon bound into the ${namespace} network namespace";
      wantedBy = [ "multi-user.target" ];
      requires = [ "${namespaceService}.service" ];
      after = [ "${namespaceService}.service" ];
      bindsTo = [ "${namespaceService}.service" ];
      partOf = [ "${namespaceService}.service" ];
      serviceConfig = {
        NetworkNamespacePath = "/run/netns/${namespace}";
        ExecStart = "${pkgs.tailscale}/bin/tailscaled --statedir=${statePath} --state=${statePath}/tailscaled.state --socket=${socketPath} --tun=${tunnelInterface} --port=${toString port}";
        RuntimeDirectory = state;
        RuntimeDirectoryMode = "0700";
        StateDirectory = state;
        Restart = "on-failure";
        # The daemon applies DNS to its own resolver even though the OS write
        # fails. Keep the host resolver and its management sockets inaccessible.
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        TemporaryFileSystem = lib.optional config.services.resolved.enable "/run/systemd/resolve:ro";
        BindReadOnlyPaths = [
          "/etc/${state}/bootstrap-resolv.conf:/etc/resolv.conf"
          "/etc/netns/${namespace}/nsswitch.conf:/etc/nsswitch.conf"
        ];
        InaccessiblePaths = [ "-/run/nscd" "-/run/systemd/resolve/io.systemd.Resolve" "-/run/dbus" ];
      };
    };
    services.${enrollService} = {
      description = "Enroll the namespaced Tailscale client with its auth key file";
      wantedBy = [ "multi-user.target" ];
      requires = [ "${daemon}.service" ];
      after = [ "${daemon}.service" ];
      serviceConfig = {
        Type = "oneshot";
        ExecStart = lib.getExe enroll;
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
      };
    };
    services.${exitNodeService} = {
      description = "Reconcile the exit node of the namespaced Tailscale client";
      after = [ "${daemon}.service" ];
      wants = [ "${daemon}.service" ];
      serviceConfig = {
        Type = "oneshot";
        ExecStart = lib.getExe exitNode;
        SuccessExitStatus = [ 75 ];
        ProtectSystem = "strict";
        ReadWritePaths = [ "-/run/${state}" ];
        ProtectHome = true;
        PrivateTmp = true;
      };
    };
    timers.${exitNodeService} = {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = "30s";
        OnUnitInactiveSec = "60s";
      };
    };
  };
}
