{ lib, pkgs, layout, profile }:

let
  inherit (layout) namespace namespaceService tunnelInterface;
  stateDirectory = "nslaunch-${namespace}";
  desktop = "nslaunch-control-${namespace}";
  desktopSocket = "/run/nslaunch-control/${namespace}.sock";
  probeKeyCredential = "wireguard-private-key";
  sources = lib.fileset.toSource {
    root = ../../pkg/nslaunch;
    fileset = lib.fileset.unions [ ../../pkg/nslaunch/wireguard-control.py ../../pkg/nslaunch/wireguard_desktop.py ];
  };
  settings = pkgs.writeText "${stateDirectory}.json" (builtins.toJSON (profile.wg // {
    inherit namespace;
    interface = tunnelInterface;
    stateDirectory = "/var/lib/${stateDirectory}";
    runtimeDirectory = "/run/${stateDirectory}";
  }));
  control = pkgs.writeShellApplication {
    name = "nslaunch-wireguard-control";
    runtimeInputs = [ pkgs.iproute2 pkgs.nftables pkgs.wireguard-tools pkgs.curl pkgs.dnsutils ];
    text = ''
      export PYTHONPATH=${../../pkg/nordvpn-wireguard-extractor}
      export SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt
      exec ${lib.getExe pkgs.python3} -s ${sources}/wireguard-control.py ${settings} "$@"
    '';
  };
in
{
  daemon = namespaceService;
  namespaceConfig = {
    environment.etc = import ./nslaunch-resolver.nix { inherit namespace; resolver = profile.wg.dns; };
    networking = { };
    systemd.network.networks = { };
    systemd.services.${namespaceService} = {
      description = "Fail-closed WireGuard namespace ${namespace}";
      wantedBy = [ "multi-user.target" ];
      after = [ "agenix.service" ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        StateDirectory = stateDirectory;
        StateDirectoryMode = "0700";
        RuntimeDirectory = stateDirectory;
        RuntimeDirectoryMode = "0700";
        ExecStart = "${lib.getExe control} up";
        ExecStopPost = "${lib.getExe control} down";
      };
    };
  };
  config.systemd = {
    timers = { };
    sockets = lib.optionalAttrs profile.wg.nordvpn {
      ${desktop} = {
        wantedBy = [ "sockets.target" ];
        socketConfig = {
          ListenStream = desktopSocket;
          Accept = true;
          DirectoryMode = "0755";
          SocketMode = "0600";
          SocketUser = profile.user;
          MaxConnections = 4;
          RemoveOnStop = true;
        };
      };
    };
    services = lib.optionalAttrs profile.wg.nordvpn {
      "${desktop}@".serviceConfig = {
        Type = "exec";
        StandardInput = "socket";
        StandardOutput = "journal";
        LoadCredential = [ "${probeKeyCredential}:${profile.wg.privateKeyFile}" ];
        ExecStart = lib.escapeShellArgs [ (lib.getExe control) "serve" profile.user probeKeyCredential ];
        RuntimeMaxSec = "26min";
        CapabilityBoundingSet = [ "CAP_SYS_ADMIN" "CAP_NET_ADMIN" ];
        NoNewPrivileges = true;
        ProtectHome = true;
        ProtectSystem = "strict";
        PrivateTmp = true;
        ReadWritePaths = [ "/run/netns" "-/var/lib/${stateDirectory}" ];
      };
    };
  };
  desktopControl = lib.optionalString profile.wg.nordvpn ''
    exec ${lib.getExe pkgs.python3} ${sources}/wireguard_desktop.py ${desktopSocket} "$@"
  '';
  maintenance = ''
    case "$1" in
      status|exits|select-exit|select-working-exit|select-peer|apply-exit) exec ${lib.getExe control} "$@" ;;
      *) echo 'Usage: sudo nsmaint wg ${layout.profileName} status|exits COUNTRY|select-exit COUNTRY HOSTNAME|select-working-exit COUNTRY|select-peer PUBLIC_KEY IP:PORT|apply-exit' >&2; exit 2 ;;
    esac
  '';
}
