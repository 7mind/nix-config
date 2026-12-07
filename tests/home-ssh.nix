{ pkgs, home-manager }:
let
  home = home-manager.lib.homeManagerConfiguration {
    inherit pkgs;
    extraSpecialArgs.cfg-meta.isLinux = pkgs.stdenv.hostPlatform.isLinux;
    modules = [
      ../modules/hm/ssh.nix
      {
        home = {
          username = "ssh-test";
          homeDirectory = "/build/home";
          stateVersion = "26.05";
        };
        smind.hm.ssh.enable = true;
        programs.ssh.settings."forge.example.invalid".User = "git";
        programs.ssh.settings."pinned.example.invalid".ControlMaster = "no";
      }
    ];
  };
  sshConfig = pkgs.writeText "home-ssh.config" home.config.home.file.".ssh/config".text;
in
# Behavioral-Effectual-GoodCommunication: OpenSSH parses the generated configuration.
pkgs.runCommand "home-ssh" { nativeBuildInputs = [ pkgs.openssh ]; } ''
  effective() { ssh -G -F ${sshConfig} "$1" > "$TMPDIR/effective"; }
  expect() { grep -Fx "$1" "$TMPDIR/effective" || { echo "$2: expected '$1'" >&2; cat ${sshConfig} >&2; exit 1; }; }

  effective git@github.com
  expect 'controlmaster auto' 'Git hosting must share connections'
  expect 'controlpersist 300' 'Shared connections must close after five idle minutes'
  expect 'serveraliveinterval 15' 'Shared connections must detect a dead peer'

  effective forge.example.invalid
  expect 'controlmaster auto' 'A Git user set by another block must share connections'

  effective git@pinned.example.invalid
  expect 'controlmaster false' 'An explicit per-host setting must win'

  effective operator@example.invalid
  expect 'controlmaster false' 'Other logins must not share connections'
  touch "$out"
''
