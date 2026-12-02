{ config, lib, pkgs, ... }:

let
  # Backport of nixpkgs PR #595136 ("opencsg: fix runtime loading of libGL",
  # commit 260b1b16, 2026-12-01) until the nixpkgs pin moves past it:
  # OpenCSG's bundled glad loader dlopen()s "libGL.so.1", which only worked
  # while Qt5 happened to pull libGL into the closure; since the Qt6 switch the
  # GL function pointers stay NULL and every OpenSCAD preview render is blank,
  # failing openscad-unstable's image tests en masse. Supersedes the earlier
  # doCheck=false workaround: the tests now run and pass.
  opencsg = pkgs.opencsg.overrideAttrs (old: {
    postPatch = (old.postPatch or "") + ''
      substituteInPlace src/glad/src/gl.cpp \
        --replace-fail '"libGL.so.1",' '"${lib.getLib pkgs.libGL}/lib/libGL.so.1",'
    '';
  });
  openscad-unstable = pkgs.openscad-unstable.override {
    inherit opencsg;
  };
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
