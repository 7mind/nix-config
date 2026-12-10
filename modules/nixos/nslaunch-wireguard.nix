{ lib, pkgs, layout, profile }:

let
  inherit (layout) namespace namespaceService tunnelInterface;
  stateDirectory = "nslaunch-${namespace}";
  settings = pkgs.writeText "${stateDirectory}.json" (builtins.toJSON (profile.wg // {
    inherit namespace;
    interface = tunnelInterface;
    stateDirectory = "/var/lib/${stateDirectory}";
    runtimeDirectory = "/run/${stateDirectory}";
  }));
  control = pkgs.writeShellApplication {
    name = "nslaunch-wireguard-control";
    runtimeInputs = [ pkgs.iproute2 pkgs.nftables pkgs.wireguard-tools ];
    text = ''
      export PYTHONPATH=${../../pkg/nordvpn-wireguard-extractor}
      export SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt
      exec ${lib.getExe pkgs.python3} -s ${../../pkg/nslaunch/wireguard-control.py} ${settings} "$@"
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
  config.systemd = { services = { }; timers = { }; };
  maintenance = ''
    case "$1" in
      status|exits|select-exit|select-peer|apply-exit) exec ${lib.getExe control} "$@" ;;
      *) echo 'Usage: sudo nsmaint wg ${layout.profileName} status|exits COUNTRY|select-exit COUNTRY HOSTNAME|select-peer PUBLIC_KEY IP:PORT|apply-exit' >&2; exit 2 ;;
    esac
  '';
}
