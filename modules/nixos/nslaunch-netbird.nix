{ config, lib, pkgs, layout, profile, ordinaryClients, policyLock }:

let
  cfg = profile.nb;
  inherit (layout) namespace namespaceService tunnelInterface instance port legacy profileName;
  client = config.services.netbird.clients.${instance};
  daemon = client.service.name;
  policyService = if legacy then "brave-netbird-network-policy" else "netbird-${instance}-network-policy";
  resolver = "1.1.1.1";
  transportMark = "0x1bd00";
  callbackPort = 53000;
  policyLockDir = "/run/${policyLock.directory}";
  policyLockUnit = "${policyLock.service}.service";
  hostname = "${config.networking.hostName}-${if legacy then "brave" else profileName}";
  networkPolicy = pkgs.writeShellApplication {
    name = policyService;
    runtimeInputs = [ pkgs.python3 pkgs.util-linux ];
    text = ''
      # Every profile also reconciles ordinary clients. Serialize those writes.
      exec 9> ${policyLockDir}/lock
      if ! flock -w 10 9; then
        echo "NetBird policy reconciliation is busy; retry on the next timer run." >&2
        exit 75
      fi
      exec python3 ${../../pkg/nslaunch/netbird-network-policy.py} ${lib.escapeShellArgs (
        [ "--exit-network" cfg.exitNetwork "--isolated-client" (lib.getExe client.wrapper) ]
        ++ lib.concatLists (lib.mapAttrsToList (_: other: [ "--ordinary-client" (lib.getExe other.wrapper) ]) ordinaryClients)
      )}
    '';
  };
  callbackRelay = pkgs.writeShellScript "${daemon}-callback-relay" ''
    exec ${pkgs.iproute2}/bin/ip netns exec ${namespace} \
      ${pkgs.socat}/bin/socat STDIO TCP4:127.0.0.1:${toString callbackPort}
  '';
  login = pkgs.writeShellApplication {
    name = "${daemon}-login";
    runtimeInputs = [ pkgs.systemd pkgs.iproute2 pkgs.util-linux pkgs.socat pkgs.coreutils ];
    text = ''
      systemctl start ${daemon}.service

      stop_proxy() {
        local pid="$1"
        kill -- "-$pid" 2>/dev/null || true
        wait "$pid" 2>/dev/null || true
      }

      cleanup_login() {
        local proxy="$1" cli="$2"
        stop_proxy "$proxy"
        if [[ -n $cli ]]; then
          kill "$cli" 2>/dev/null || true
          wait "$cli" 2>/dev/null || true
        fi
      }

      # PKCE listens in the daemon's netns, but the ordinary browser is on the host.
      setsid socat \
        TCP4-LISTEN:${toString callbackPort},bind=127.0.0.1,reuseaddr,fork \
        ${lib.escapeShellArg "EXEC:${callbackRelay},nofork"} &
      proxy_pid=$!
      login_pid=""
      trap 'cleanup_login "$proxy_pid" "$login_pid"' EXIT
      trap 'exit 129' HUP
      trap 'exit 130' INT
      trap 'exit 143' TERM

      proxy_ready=false
      max_attempts=50
      retry_delay=0.1
      for ((attempt=0; attempt<max_attempts; attempt++)); do
        if ! kill -0 "$proxy_pid" 2>/dev/null; then
          break
        fi
        if [[ $(ss -H -ltnp 'sport = :${toString callbackPort}') == *"pid=$proxy_pid,"* ]]; then
          proxy_ready=true
          break
        fi
        sleep "$retry_delay"
      done
      if [[ $proxy_ready != true ]]; then
        echo "Cannot reserve localhost:${toString callbackPort} for NetBird login; another login may be active" >&2
        exit 1
      fi

      echo "Complete SSO in your ordinary browser, not the isolated Brave instance."
      ${lib.getExe client.wrapper} up \
        --management-url ${lib.escapeShellArg cfg.managementUrl} \
        --hostname ${lib.escapeShellArg hostname} "$@" &
      login_pid=$!
      login_status=0
      wait "$login_pid" || login_status=$?
      login_pid=""
      stop_proxy "$proxy_pid"
      trap - EXIT
      if [[ $login_status -ne 0 ]]; then
        exit "$login_status"
      fi
      systemctl start ${policyLockUnit}
      exec ${lib.getExe networkPolicy}
    '';
  };
in
{
  inherit daemon;
  maintenance = ''
    case "$1" in
      login) shift; exec ${lib.getExe login} "$@" ;;
      apply-exit)
        if [[ $# != 1 ]]; then echo "This operation takes no arguments" >&2; exit 2; fi
        exec systemctl start ${policyService}.service
        ;;
      *) exec ${lib.getExe client.wrapper} "$@" ;;
    esac
  '';
  namespaceConfig = import ./nslaunch-namespace.nix {
    inherit pkgs layout daemon resolver transportMark;
    bootstrapName = daemon;
    bootstrapResolver = resolver;
  };
  config = {
    services.netbird.clients.${instance} = {
      inherit port;
      interface = tunnelInterface;
      hardened = false;
      ui.enable = false;
      openFirewall = false;
      openInternalFirewall = false;
      environment = {
        NB_DISABLE_SSH_CONFIG = "true";
        NB_FWMARK_BASE = transportMark;
      };
      config = {
        DisableDNS = true;
        DisableIPv6 = false;
        DisableServerRoutes = true;
        ServerSSHAllowed = false;
        RemoteJobsAllowed = false;
      };
    };
    systemd.services.${daemon} = {
      requires = [ "${namespaceService}.service" ];
      after = [ "${namespaceService}.service" ];
      bindsTo = [ "${namespaceService}.service" ];
      partOf = [ "${namespaceService}.service" ];
      serviceConfig = {
        NetworkNamespacePath = "/run/netns/${namespace}";
        RuntimeDirectoryMode = lib.mkForce "0700";
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        TemporaryFileSystem = lib.optional config.services.resolved.enable "/run/systemd/resolve:ro";
        BindReadOnlyPaths = [
          "/etc/${daemon}/bootstrap-resolv.conf:/etc/resolv.conf"
          "/etc/netns/${namespace}/nsswitch.conf:/etc/nsswitch.conf"
        ];
        InaccessiblePaths = [ "-/run/nscd" "-/run/systemd/resolve/io.systemd.Resolve" "-/run/dbus" ];
      };
    };
    systemd.services.${policyService} = {
      description = "Reconcile the NetBird exit network for ${profileName}";
      requires = [ policyLockUnit ];
      after = [ "${daemon}.service" policyLockUnit ]
        ++ lib.mapAttrsToList (_: other: "${other.service.name}.service") ordinaryClients;
      serviceConfig = {
        Type = "oneshot";
        ExecStart = lib.getExe networkPolicy;
        SuccessExitStatus = [ 75 ];
        TimeoutStartSec = (1 + builtins.length (builtins.attrNames ordinaryClients)) * 60;
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        ReadWritePaths = [ policyLockDir ];
      };
    };
    systemd.timers.${policyService} = {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = "10s";
        OnUnitInactiveSec = "15s";
      };
    };
  };
}
