{ pkgs }:
let
  name = "smind-nvtop-admin";
in
{
  path = "/run/current-system/sw/bin/${name}";
  package = pkgs.writeShellApplication {
    inherit name;
    text = ''
      [[ $# == 0 ]] || exit 64
      unset XDG_CONFIG_HOME XDG_CONFIG_DIRS
      export HOME=/root
      exec ${pkgs.lib.getExe pkgs.nvtop} --config-file /root/.config/nvtop/interface.ini
    '';
  };
}
