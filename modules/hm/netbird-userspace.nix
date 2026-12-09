{ config, lib, pkgs, ... }:
# An unprivileged NetBird peer that runs beside (and independently of) a system
# NetBird daemon: netstack mode, no TUN device, no firewall or DNS changes,
# inbound blocked. Its SOCKS5 proxy on loopback carries local TCP forwards to
# peers of that network.
#
# The peer identity lives in a profile file under stateDir and is created on first start from a
# setup key read from setupKeyFile; once the peer is registered the key is no
# longer needed and should be deleted. Without the key file and without an
# identity the service fails rather than falling back to interactive login.
let
  cfg = config.smind.hm.netbirdUserspace;
  socket = "unix://%t/netbird-userspace.sock";

  forwardType = lib.types.submodule {
    options = {
      listenPort = lib.mkOption {
        type = lib.types.port;
        description = "Port on 127.0.0.1 to listen on.";
      };
      host = lib.mkOption {
        type = lib.types.str;
        description = "Address of the target peer in the NetBird network.";
      };
      port = lib.mkOption {
        type = lib.types.port;
        description = "Port on the target peer.";
      };
    };
  };

  start = pkgs.writeShellScript "netbird-userspace-up" ''
    set -eu
    state=${lib.escapeShellArg cfg.stateDir}
    key=${lib.escapeShellArg cfg.setupKeyFile}
    mkdir -p -m 700 "$state"
    set -- up --foreground-mode --config "$state/config.json" \
      --daemon-addr "unix://$XDG_RUNTIME_DIR/netbird-userspace.sock" --log-file console \
      --hostname ${lib.escapeShellArg cfg.hostname} --wireguard-port ${toString cfg.wireguardPort} \
      --block-inbound --disable-dns --disable-server-routes
    if [ -f "$key" ]; then
      set -- "$@" --setup-key-file "$key"
    elif ! ls "$state"/*/*.json >/dev/null 2>&1; then
      # The client keeps the identity in a profile file, $state/<user>/<id>.json.
      echo "netbird-userspace: no identity in $state and no setup key at $key" >&2
      exit 1
    fi
    exec ${cfg.package}/bin/netbird "$@"
  '';
in
{
  options.smind.hm.netbirdUserspace = {
    enable = lib.mkEnableOption "an unprivileged userspace NetBird peer with local TCP forwards";
    package = lib.mkPackageOption pkgs "netbird" { };
    hostname = lib.mkOption {
      type = lib.types.str;
      description = "Peer name in the NetBird network.";
    };
    stateDir = lib.mkOption {
      type = lib.types.str;
      default = "${config.home.homeDirectory}/.local/state/netbird-userspace/state";
      description = "Where the peer identity and state persist.";
    };
    setupKeyFile = lib.mkOption {
      type = lib.types.str;
      default = "${config.home.homeDirectory}/.config/netbird-userspace.key";
      description = "Setup key used for the first enrollment only; delete it once the peer is registered.";
    };
    wireguardPort = lib.mkOption {
      type = lib.types.port;
      default = 51821;
      description = "WireGuard UDP port; must differ from a system NetBird daemon's 51820.";
    };
    socksPort = lib.mkOption {
      type = lib.types.port;
      default = 1081;
      description = "Port of the SOCKS5 proxy on 127.0.0.1.";
    };
    forwards = lib.mkOption {
      type = lib.types.attrsOf forwardType;
      default = { };
      description = "Local TCP forwards to peers, as unit netbird-userspace-fwd-NAME.";
    };
  };

  config = lib.mkIf cfg.enable {
    systemd.user.services = {
      netbird-userspace = {
        Unit = {
          Description = "Userspace NetBird peer ${cfg.hostname}, SOCKS5 on 127.0.0.1:${toString cfg.socksPort}";
          Wants = [ "network-online.target" ];
          After = [ "network-online.target" ];
        };
        Service = {
          Environment = [
            "NB_USE_NETSTACK_MODE=true"
            "NB_SOCKS5_LISTENER_ADDRESS=127.0.0.1"
            "NB_SOCKS5_LISTENER_PORT=${toString cfg.socksPort}"
            "NB_STATE_DIR=${cfg.stateDir}"
            "NB_DAEMON_ADDR=${socket}"
            "NB_DISABLE_DNS=true"
          ];
          ExecStart = "${start}";
          Restart = "on-failure";
          RestartSec = 10;
          UMask = "0077";
          NoNewPrivileges = true;
        };
        Install.WantedBy = [ "default.target" ];
      };
    } // lib.mapAttrs' (name: fwd: lib.nameValuePair "netbird-userspace-fwd-${name}" {
      Unit = {
        Description = "Forward 127.0.0.1:${toString fwd.listenPort} to ${fwd.host}:${toString fwd.port} via userspace NetBird";
        BindsTo = [ "netbird-userspace.service" ];
        After = [ "netbird-userspace.service" ];
      };
      Service = {
        ExecStart = "${pkgs.socat}/bin/socat TCP-LISTEN:${toString fwd.listenPort},bind=127.0.0.1,reuseaddr,fork SOCKS5-CONNECT:127.0.0.1:${toString cfg.socksPort}:${fwd.host}:${toString fwd.port}";
        Restart = "always";
        RestartSec = 5;
        NoNewPrivileges = true;
      };
      Install.WantedBy = [ "netbird-userspace.service" ];
    }) cfg.forwards;

    home.packages = [
      (pkgs.writeShellScriptBin "netbird-userspace" ''
        exec ${cfg.package}/bin/netbird --daemon-addr "unix://$XDG_RUNTIME_DIR/netbird-userspace.sock" "$@"
      '')
    ];
  };
}
