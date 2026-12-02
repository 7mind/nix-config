{ config, lib, pkgs, ... }:

let
  # openscad-unstable's check phase is a golden-image comparison suite rendered
  # under mesa's llvmpipe. Since the 2026-11 toolchain bump (Mesa/LLVM 21) the
  # rendered images no longer match the expected ones and the build fails with
  # ~2700 render-test failures (EGL contexts work, non-render tests pass).
  # No substitute exists on cache.nixos.org either. Skip the suite until
  # upstream regenerates the expected images; the application is used on real
  # GPUs where rendering is unaffected.
  openscad-unstable = pkgs.openscad-unstable.overrideAttrs (old: {
    doCheck = false;
  });
in
{
  options = {
    smind.hm.apps.prusa-3d-printing.enable = lib.mkEnableOption "3D model design and printing software (Prusa specific)";
  };

  config = lib.mkIf config.smind.hm.apps.prusa-3d-printing.enable {
    home.packages = with pkgs; [
      prusa-slicer
      orca-slicer

      freecad
      openscad-unstable
      blender
      solvespace
      dune3d

      meshlab
    ];
  };
}
