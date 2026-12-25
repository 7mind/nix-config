{ pkgs, inputs }:
let
  lib = pkgs.lib;
  home = inputs.home-manager.lib.homeManagerConfiguration {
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
          exposeTcp.relay = {
            port = 8443;
            target = "192.0.2.10:443";
            allowFrom = [ "100.64.0.9" "fd7a:115c:a1e0::9" ];
          };
          httpsOrigin.api = {
            listenPort = 28080;
            serverName = "api.example.test";
            via = "100.64.0.10:443";
          };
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
  existing = (home.extendModules {
    modules = [ {
      smind.hm.tsnetForward = {
        shellServer = "existing";
        shellPorts.exposeTsshd = { from = 61010; to = 61019; };
        exposeTcp.dns = { port = 53; target = "192.0.2.1:53"; };
        exposeUdp.dns = { port = 53; target = "192.0.2.1:53"; };
      };
    } ];
  }).config;
  system = (import (pkgs.path + "/nixos/lib/eval-config.nix") {
    inherit pkgs;
    system = pkgs.stdenv.hostPlatform.system;
    specialArgs = { inherit inputs; cfg-meta.isLinux = true; };
    modules = [
      ../modules/nix-generic/env-settings.nix
      ../modules/nixos/ssh.nix
      ({ lib, ... }: {
        options.smind.isDesktop = lib.mkEnableOption "desktop fixture";
        config = {
          smind.ssh.mode = "safe";
          system.stateVersion = "26.05";
        };
      })
    ];
  }).config;
  systemPortDirectives = builtins.filter (match: match != null) (map
    (builtins.match "[[:blank:]]*#!![[:blank:]]+TsshdPort[[:blank:]]+([0-9]+)-([0-9]+)")
    (lib.splitString "\n" system.environment.etc."ssh/ssh_config".text));
  systemPorts = lib.range
    (lib.toInt (builtins.elemAt (builtins.head systemPortDirectives) 0))
    (lib.toInt (builtins.elemAt (builtins.head systemPortDirectives) 1));
  exposed = home.config.smind.hm.tsnetForward;
  firewall = system.networking.firewall;
  acceptsUdp = port: builtins.elem port firewall.allowedUDPPorts
    || builtins.any (range: range.from <= port && port <= range.to) firewall.allowedUDPPortRanges;
  sshConfig = pkgs.writeText "tsnet-forward-ssh.config" home.config.home.file.".ssh/config".text;
  execStartFor = config: pkgs.lib.concatStringsSep " " (pkgs.lib.toList config.systemd.user.services.tsnet-forward.Service.ExecStart);
  execStart = execStartFor home.config;
  argsFile = pkgs.writeText "tsnet-forward-args" (builtins.concatStringsSep "\n" (pkgs.lib.splitString " " execStart));
  existingHas = flag: target: pkgs.lib.hasInfix " ${flag} ${target} " " ${execStartFor existing} ";
in
assert lib.assertMsg (builtins.length systemPortDirectives == 1) "The system SSH config must select a tsshd port range";
assert lib.assertMsg (systemPorts == lib.range exposed.shellPorts.exposeTsshd.from exposed.shellPorts.exposeTsshd.to
  && builtins.all (port: exposed.exposeUdp."udp-${toString port}".port == port) systemPorts)
  "The system tssh range must agree with the default UDP forwards";
assert lib.assertMsg (builtins.all acceptsUdp systemPorts) "The native firewall must accept every managed tsshd port";
assert lib.assertMsg (builtins.all acceptsUdp (lib.range 61001 61999)) "The firewall must keep the upstream tsshd range during rollout";
assert home.config.systemd.user.services ? etserver;
assert !(existing.systemd.user.services ? etserver);
assert !(builtins.elem pkgs.eternal-terminal existing.home.packages);
assert builtins.all (existingHas "-expose-tcp") [ "22=127.0.0.1:22" "2022=127.0.0.1:2022" "53=192.0.2.1:53" ];
assert builtins.all (existingHas "-expose-udp") [ "60000=127.0.0.1:60000" "61010=127.0.0.1:61010" "61019=127.0.0.1:61019" "53=192.0.2.1:53" ];
assert !(existingHas "-expose-udp" "61000=127.0.0.1:61000");
assert existingHas "-udp" "127.0.0.2:61000=100.64.0.1:61000";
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
  has '8443=192.0.2.10:443' "$args" 'exposeTcp with allowFrom still exposes the port'
  has '8443=100.64.0.9' "$args" 'allowFrom must reach the binary'
  has '8443=fd7a:115c:a1e0::9' "$args" 'every allowed source must reach the binary'
  [ "$(grep -cx -- '-allow-from' "$args")" = 2 ] || fail 'one flag per allowed source, none for ports without allowFrom'
  has '127.0.0.1:28080=api.example.test@100.64.0.10:443' "$args" 'httpsOrigin must reach the binary'

  # The binary accepts every generated flag: it gets as far as the missing
  # identity, which it checks after parsing.
  HOME=$TMPDIR ${execStart} 2> err && fail 'expected a refusal without identity'
  grep -F 'no identity in /build/home/.local/state/tsnet-forward' err >/dev/null || { cat err >&2; fail 'flags were not all accepted'; }
  touch "$out"
''
