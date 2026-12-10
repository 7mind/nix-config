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
  hostname = "${config.networking.hostName}-${if legacy then "brave" else profileName}";
  enroll = pkgs.writeShellApplication {
    name = enrollService;
    runtimeInputs = [ pkgs.tailscale pkgs.jq pkgs.coreutils ];
    text = ''
      socket=${lib.escapeShellArg socketPath}
      key_file=${lib.escapeShellArg cfg.authKeyFile}
      for _ in $(seq 60); do
        [[ -S $socket ]] && break
        sleep 0.5
      done
      if [[ ! -S $socket ]]; then
        echo "The namespaced Tailscale daemon socket $socket did not appear." >&2
        exit 1
      fi
      backend_state=$(tailscale --socket="$socket" status --json | jq -r .BackendState)
      if [[ $backend_state == Running ]]; then
        exit 0
      fi
      if [[ ! -r $key_file ]]; then
        echo "The namespaced Tailscale client is not enrolled and the auth key file $key_file is not readable." >&2
        exit 1
      fi
      # Only the key's path reaches the command line.
      tailscale --socket="$socket" up --auth-key="file:$key_file" \
        --hostname=${lib.escapeShellArg hostname} --accept-dns
    '';
  };
  exitNode = pkgs.writeShellApplication {
    name = exitNodeService;
    runtimeInputs = [ pkgs.tailscale pkgs.jq ];
    text = ''
      socket=${lib.escapeShellArg socketPath}
      if [[ ! -S $socket ]]; then
        echo "The namespaced Tailscale daemon socket $socket is not available." >&2
        exit 75
      fi
      backend_state=$(tailscale --socket="$socket" status --json | jq -r .BackendState)
      if [[ $backend_state != Running ]]; then
        echo "The namespaced Tailscale client is not enrolled yet." >&2
        exit 75
      fi
      tailscale --socket="$socket" set --exit-node=${lib.escapeShellArg cfg.exitNode} --accept-dns=true
    '';
  };
in
{
  inherit daemon;
  maintenance = ''
    case "$1" in
      enroll|apply-exit)
        if [[ $# != 1 ]]; then echo "This operation takes no arguments" >&2; exit 2; fi
        if [[ $1 == enroll ]]; then
          exec systemctl start ${enrollService}.service
        fi
        exec systemctl start ${exitNodeService}.service
        ;;
      login|up)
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
