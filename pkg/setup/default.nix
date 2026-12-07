{ lib, writeShellApplication, callPackage, coreutils, gnugrep, gnused, git }:

let
  # nix, ssh, sudo and hostname are left to the caller's PATH on purpose: nix
  # has to suit the machine's daemon and store, ssh reads the caller's
  # configuration and agent, sudo only works as the system's setuid binary, and
  # hostname is the machine's answer about itself.
  tools = [ coreutils gnugrep gnused git (callPackage ../resock { }) ];
in
writeShellApplication {
  name = "setup";
  runtimeInputs = tools;
  # What the line above puts ahead of the caller's PATH, so that setup can hand
  # an activation the PATH its caller had.
  runtimeEnv.NIX_CONFIG_SETUP_TOOLS = lib.makeBinPath tools;
  text = builtins.readFile ./setup.sh;
  meta.description = "Build and deploy the standalone Home Manager profiles of a configuration flake";
}
