{ pkgs, lib, config, ... }:

{
  options.smind.llm.enable = lib.mkEnableOption "local Stable Diffusion tools";

  config = lib.mkIf config.smind.llm.enable {
    environment.systemPackages = [ pkgs.stable-diffusion-cpp-rocm ];
  };
}
