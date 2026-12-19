{ config, lib, pkgs, ... }:

let
  nvtopAdmin = import ../../lib/tmux-nvtop-admin.nix { inherit pkgs; };
  inherit (config.smind.security.sudo) nvtop-wheel;
in
{
  options = {
    smind.security.sudo.wheel-permissive-rules = lib.mkEnableOption "passwordless access to nix, systemd and Home Manager secret refresh commands for wheel group";
    smind.security.sudo.wheel-passwordless = lib.mkEnableOption "passwordless sudo wheel group";
    smind.security.sudo.nvtop-wheel = lib.mkEnableOption "passwordless root NVTOP without command-line arguments for members of wheel";
  };

  config = {
    environment.systemPackages = lib.optional nvtop-wheel nvtopAdmin.package;
    security.sudo.extraRules =
      let
        profile = "/etc/profiles/per-user/*/bin";
        global = "/run/current-system/sw/bin";
        binaries = [
          "/nix/var/nix/profiles/system/bin/switch-to-configuration"
          "${global}/nixos-rebuild"
          "${global}/nix"
          "${global}/nix-env"
          "${global}/pkill"
          "${profile}/systemctl"
          "${profile}/journalctl"
        ];
      in

      [
        (lib.mkIf
          config.smind.security.sudo.wheel-permissive-rules
          {
            groups = [ "wheel" ];
            commands = map
              (b: {
                command = b;
                options = [ "NOPASSWD" ];
              })
              binaries;
          }
        )

        (lib.mkIf nvtop-wheel {
          groups = [ "wheel" ];
          runAs = "root";
          commands = [ {
            command = ''${nvtopAdmin.path} ""'';
            options = [ "NOPASSWD" "NOSETENV" ];
          } ];
        })

        (lib.mkIf
          config.smind.security.sudo.wheel-passwordless
          {
            groups = [ "wheel" ];
            commands = map
              (b: {
                command = "ALL";
                options = [ "NOPASSWD" ];
              })
              binaries;
          }
        )
      ];
  };
}
