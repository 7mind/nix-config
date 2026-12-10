{ pkgs, home-manager }:
let
  home = home-manager.lib.homeManagerConfiguration {
    inherit pkgs;
    extraSpecialArgs.cfg-meta.isLinux = pkgs.stdenv.hostPlatform.isLinux;
    modules = [
      ../modules/hm/tsnet-forward.nix
      {
        home = {
          username = "tsnet-test";
          homeDirectory = "/build/home";
          stateVersion = "26.05";
        };
        programs.ssh.enable = true;
        smind.hm.tsnetForward = {
          enable = true;
          hostname = "test-node";
          exposeShell = true;
          exitNode = true;
          exitNodePrivateRanges = true;
          advertiseRoutes = [ "10.4.0.0/15" "10.224.1.100/32" ];
          shellHosts = {
            alpha-ts = {
              address = "100.64.0.1";
              loopback = "127.0.0.2";
              user = "alice";
              hostKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAlphaAlphaAlphaAlphaAlphaAlphaAlphaAlphaAl";
            };
            beta-ts = {
              address = "100.64.0.2";
              loopback = "127.0.0.3";
              user = "bob";
              etPort = 2222;
              hostKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBetaBetaBetaBetaBetaBetaBetaBetaBetaBetaBeta";
            };
          };
        };
      }
    ];
  };
  sshConfig = pkgs.writeText "tsnet-forward-ssh.config" home.config.home.file.".ssh/config".text;
  execStart = pkgs.lib.concatStringsSep " " (pkgs.lib.toList home.config.systemd.user.services.tsnet-forward.Service.ExecStart);
  argsFile = pkgs.writeText "tsnet-forward-args" (builtins.concatStringsSep "\n" (pkgs.lib.splitString " " execStart));
in
# Behavioral-Effectual-GoodCommunication: OpenSSH parses the generated aliases
# and the real binary parses the generated command line.
pkgs.runCommand "tsnet-forward-module" { nativeBuildInputs = [ pkgs.openssh ]; } ''
  fail() { echo "$1" >&2; exit 1; }
  has() { grep -Fx -- "$1" "$2" >/dev/null || { cat "$2" >&2; fail "$3: expected '$1'"; }; }

  ssh -G -F ${sshConfig} alpha-ts > effective
  has 'hostname 127.0.0.2' effective 'Each host is reached on its own loopback address'
  has 'port 22122' effective 'SSH goes to the shared SSH forward port'
  has 'user alice' effective 'The login comes from the host entry'
  has 'hostkeyalias alpha-ts' effective 'Host keys are pinned per alias'
  has 'stricthostkeychecking true' effective 'Unknown host keys must be refused'
  known=$(sed -n 's/^userknownhostsfile //p' effective)
  has 'alpha-ts ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAlphaAlphaAlphaAlphaAlphaAlphaAlphaAlphaAl' "$known" 'OpenSSH looks the key up by alias'
  has '[127.0.0.2]:22122 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAlphaAlphaAlphaAlphaAlphaAlphaAlphaAlphaAl' "$known" 'tssh looks the key up by address'
  grep -Ex '[[:space:]]*#!! TsshdPort 61000-61009' ${sshConfig} >/dev/null || fail 'tssh must learn the tsshd port range'

  args=${argsFile}
  has '127.0.0.2:22122=100.64.0.1:22' "$args" 'SSH forward of alpha'
  has '127.0.0.3:22123=100.64.0.2:2222' "$args" 'ET forward uses the host ET port'
  has '127.0.0.3:60000=100.64.0.2:60000' "$args" 'mosh ports keep their number'
  has '127.0.0.2:61009=100.64.0.1:61009' "$args" 'tsshd ports keep their number'
  has '22=127.0.0.1:22' "$args" 'exposeShell serves SSH'
  has '2022=127.0.0.1:2022' "$args" 'exposeShell serves ET'
  grep -Fx -- '-exit-node' "$args" >/dev/null || fail 'exitNode must reach the binary'
  grep -Fx -- '-exit-node-private-ranges' "$args" >/dev/null || fail 'exitNodePrivateRanges must reach the binary'
  has '10.4.0.0/15' "$args" 'advertiseRoutes must reach the binary'
  has '10.224.1.100/32' "$args" 'every advertised route must reach the binary'
  [ "$(grep -cx -- '-advertise-route' "$args")" = 2 ] || fail 'one flag per advertised route'
  [ "$(grep -cx -- '-udp' "$args")" = 40 ] || fail 'two hosts x 20 UDP ports'
  [ "$(grep -cx -- '-expose-udp' "$args")" = 20 ] || fail '20 exposed UDP ports'

  # The binary accepts every generated flag: it gets as far as the missing
  # identity, which it checks after parsing.
  HOME=$TMPDIR ${execStart} 2> err && fail 'expected a refusal without identity'
  grep -F 'no identity in /build/home/.local/state/tsnet-forward' err >/dev/null || { cat err >&2; fail 'flags were not all accepted'; }
  touch "$out"
''
