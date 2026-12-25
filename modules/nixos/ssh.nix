{ config, lib, pkgs, ... }:

let
  cfg = config.smind.ssh;
  tsshdPorts = import ../../lib/tsshd-ports.nix;
  upstreamTsshdPorts = { from = 61001; to = 61999; };
  permitTty = config.services.openssh.settings.PermitTTY or true;
  allowsTty = permitTty == true || (builtins.isString permitTty && lib.toLower permitTty == "yes");
in
{
  options = {
    smind.ssh.mode = lib.mkOption {
      type = lib.types.nullOr (lib.types.enum [ "permissive" "safe" ]);
      default = null;
      description = ''
        SSH server mode:
        - null: SSH not managed by this module
        - "permissive": SSH enabled with root login allowed (password auth enabled)
        - "safe": Hardened SSH (key-only auth, group-based access, tsshd when PTYs are allowed)
      '';
    };
  };

  config = lib.mkMerge [
    (lib.mkIf (cfg.mode == "permissive") {
      services.openssh = {
        enable = true;
        settings = {
          PermitRootLogin = "yes";
        };
        openFirewall = true;
      };
    })

    (lib.mkIf (cfg.mode == "safe") {
      users.groups.ssh-users.gid = 600;

      services.openssh = {
        enable = true;
        settings = {
          PermitRootLogin = lib.mkDefault "prohibit-password";
          PasswordAuthentication = false;
          KbdInteractiveAuthentication = false;
          AllowUsers = [ "root" ];
        };
        extraConfig = ''
          Match group ssh-users
            AllowUsers *
        '';
        openFirewall = true;
      };
    })

    (lib.mkIf (cfg.mode == "safe" && allowsTty) {
      environment.systemPackages = [ pkgs.tsshd ];
      # Keep the upstream range reachable for clients that have not switched yet.
      networking.firewall.allowedUDPPortRanges = [ upstreamTsshdPorts ];
      networking.firewall.allowedUDPPorts = builtins.filter
        (port: port < upstreamTsshdPorts.from || port > upstreamTsshdPorts.to)
        (lib.range tsshdPorts.from tsshdPorts.to);

      # Eternal Terminal alongside tsshd: a reconnecting remote shell on its
      # default TCP port. Telemetry is hard-disabled twice over: the shared
      # overlay compiles the telemetry subsystem out of the binary
      # (-DDISABLE_TELEMETRY), and `telemetry = false` is explicit here because
      # upstream's shipped et.cfg defaults it to true.
      services.eternal-terminal = {
        enable = true;
        telemetry = false;
      };
      networking.firewall.allowedTCPPorts = [ config.services.eternal-terminal.port ];
    })
  ];
}
