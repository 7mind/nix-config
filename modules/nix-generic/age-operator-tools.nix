{
  config,
  lib,
  cfg-flakes,
  ...
}:

{
  options.smind.age.operatorTools.enable =
    lib.mkEnableOption "system-wide secretctl on a secrets operator workstation";

  config = lib.mkIf config.smind.age.operatorTools.enable {
    environment.systemPackages = [ cfg-flakes.secretctl ];
  };
}
