{ config, lib, pkgs, ... }:

let
  group = config.smind.bandwhich.captureGroup;
in
{
  options.smind.bandwhich.captureGroup = lib.mkOption {
    type = lib.types.strMatching "[A-Za-z_][A-Za-z0-9_.-]*";
    description = "Existing host group allowed to run Bandwhich with raw packet access.";
  };

  config = {
    security.wrappers.bandwhich = {
      owner = "root";
      inherit group;
      source = lib.getExe pkgs.bandwhich;
      capabilities = "cap_net_raw+ep";
      permissions = "0750";
    };

    system-manager.preActivationAssertions.bandwhichGroup = {
      enable = true;
      script = ''
        if ! ${lib.getExe' pkgs.getent "getent"} group ${lib.escapeShellArg group} >/dev/null; then
          echo "Bandwhich capture group '${group}' must exist before deployment." >&2
          exit 1
        fi
      '';
    };
  };
}
