{ lib, stdenv, writeShellApplication, callPackage, coreutils, flock, gnugrep, gnused, git }:

let
  # nix, ssh, sudo, hostname and the id that names the caller are left to the
  # caller's PATH on purpose: nix has to suit the machine's daemon and store,
  # ssh reads the caller's configuration and agent, sudo only works as the
  # system's setuid binary, and who and where one is are the machine's answers
  # (an id from the store cannot ask the host's directory services).
  tools = [ coreutils flock gnugrep gnused git (callPackage ../resock { }) ];
in
writeShellApplication {
  name = "setup";
  runtimeInputs = tools;
  # Embed the tools path and the nix eval --apply functions as shell words.
  text = builtins.replaceStrings
    [ "@tools@" "@metaLines@" "@signingKeyLine@" "@hostLines@" ]
    (map lib.escapeShellArg [
      (lib.makeBinPath tools)
      (builtins.readFile ./meta-lines.nix)
      (builtins.readFile ./signing-key-line.nix)
      (builtins.readFile ./host-lines.nix)
    ])
    (builtins.readFile ./system.sh + "\n" + builtins.readFile ./setup.sh);
  # Only the syntax check is part of the build. ShellCheck runs in the flake
  # check (tests/default.nix): a newer ShellCheck with a new finding must fail
  # that check, not keep a checkout from building the tool that deploys it.
  checkPhase = ''
    runHook preCheck
    ${stdenv.shellDryRun} "$target"
    runHook postCheck
  '';
  meta.description = "Build and deploy systems and Home Manager profiles from a configuration flake";
}
