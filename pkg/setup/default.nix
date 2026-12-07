{ writeShellApplication, callPackage, coreutils, gnugrep, gnused, git }:

writeShellApplication {
  name = "setup";
  # nix, ssh, sudo and hostname are left to the caller's PATH on purpose: nix
  # has to suit the machine's daemon and store, ssh reads the caller's
  # configuration and agent, sudo only works as the system's setuid binary, and
  # hostname is the machine's answer about itself.
  runtimeInputs = [ coreutils gnugrep gnused git (callPackage ../resock { }) ];
  text = builtins.readFile ./setup.sh;
  meta.description = "Build and deploy the standalone Home Manager profiles of a configuration flake";
}
