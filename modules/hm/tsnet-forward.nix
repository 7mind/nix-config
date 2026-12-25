{ config, lib, pkgs, ... }:
# An unprivileged Tailscale node (tsnet; see pkg/tsnet-forward) that forwards
# loopback TCP and UDP ports to tailnet addresses and exposes chosen ports of
# the node to the tailnet, relayed to the host; the node answers nothing else.
# It runs beside a system tailscaled, which it does not touch, and can sit in
# another tailnet.
#
# The node identity persists in stateDir and is created on first start from
# the auth key in authKeyFile; delete the key file once the node is enrolled.
#
# httpsOrigin serves plain HTTP on a loopback port and sends each request as
# HTTPS to a server name through a tailnet address that leads to it; only
# processes of this account may connect, as the node's identity is the
# credential (Linux only). exposeTcp.<name>.allowFrom limits an exposed port
# to the given tailnet source addresses.
#
# Two presets build on the raw forwards for remote shells:
# - shellHosts: reach tailnet hosts over SSH, Eternal Terminal, tssh (UDP)
#   and mosh, each on its own loopback address with one port layout
#   (shellPorts), with an SSH alias per host and pinned host keys;
# - exposeShell: serve those protocols on this node, using a per-user
#   Eternal Terminal server on loopback or existing host services.
let
  cfg = config.smind.hm.tsnetForward;
  package = pkgs.callPackage ../../pkg/tsnet-forward { };
  ports = cfg.shellPorts;

  forwardType = lib.types.submodule {
    options = {
      listenAddress = lib.mkOption {
        type = lib.types.str;
        default = "127.0.0.1";
        description = "Loopback address to listen on.";
      };
      listenPort = lib.mkOption {
        type = lib.types.port;
        description = "Port on listenAddress.";
      };
      target = lib.mkOption {
        type = lib.types.str;
        description = "HOST:PORT on the tailnet.";
      };
    };
  };

  exposeOptions = {
    port = lib.mkOption {
      type = lib.types.port;
      description = "Port of the node on the tailnet.";
    };
    target = lib.mkOption {
      type = lib.types.str;
      description = "HOST:PORT on the host's network to relay to.";
    };
  };

  exposeType = lib.types.submodule { options = exposeOptions; };

  exposeTcpType = lib.types.submodule {
    options = exposeOptions // {
      allowFrom = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [ ];
        example = [ "100.64.0.9" "fd7a:115c:a1e0::9" ];
        description = "Tailnet addresses the port accepts connections from; empty accepts every node the tailnet policy lets through.";
      };
    };
  };

  httpsOriginType = lib.types.submodule {
    options = {
      listenAddress = lib.mkOption {
        type = lib.types.str;
        default = "127.0.0.1";
        description = "Loopback address to listen on for plain HTTP.";
      };
      listenPort = lib.mkOption {
        type = lib.types.port;
        description = "Port on listenAddress.";
      };
      serverName = lib.mkOption {
        type = lib.types.str;
        description = "Host name the requests go to over HTTPS: the certificate name and the Host header.";
      };
      via = lib.mkOption {
        type = lib.types.str;
        description = "Tailnet HOST:PORT that leads to serverName's HTTPS port.";
      };
    };
  };

  portRangeType = lib.types.submodule {
    options = {
      from = lib.mkOption { type = lib.types.port; };
      to = lib.mkOption { type = lib.types.port; };
    };
  };

  shellHostType = lib.types.submodule {
    options = {
      address = lib.mkOption {
        type = lib.types.str;
        description = "Tailnet address of the host.";
      };
      loopback = lib.mkOption {
        type = lib.types.str;
        description = ''
          Loopback address that stands for the host here. Each host needs its
          own: tssh and mosh reach the server on the UDP port it listens on,
          so two hosts cannot share local UDP ports.
        '';
      };
      user = lib.mkOption {
        type = lib.types.str;
        description = "Login on the host.";
      };
      hostKey = lib.mkOption {
        type = lib.types.str;
        description = "The host's SSH public key (\"ssh-ed25519 AAAA...\"), read over an authenticated path.";
      };
      etPort = lib.mkOption {
        type = lib.types.port;
        default = 2022;
        description = "Eternal Terminal server port on the host.";
      };
    };
  };

  range = r: lib.range r.from r.to;
  shellUdpPorts = range ports.tsshd ++ range ports.mosh;

  forwardArgs = flag: forwards:
    map (f: "-${flag} ${f.listenAddress}:${toString f.listenPort}=${f.target}") (lib.attrValues forwards);
  exposeArgs = flag: exposed:
    map (e: "-${flag} ${toString e.port}=${e.target}") (lib.attrValues exposed);
  allowFromArgs = exposed:
    lib.concatMap (e: map (address: "-allow-from ${toString e.port}=${address}") e.allowFrom) (lib.attrValues exposed);
  httpsOriginArgs = origins:
    map (o: "-https-origin ${o.listenAddress}:${toString o.listenPort}=${o.serverName}@${o.via}") (lib.attrValues origins);

  shellKnownHosts = pkgs.writeText "known_hosts_tsnet" (lib.concatStrings (lib.mapAttrsToList (alias: h: ''
    ${alias} ${h.hostKey}
    [${h.loopback}]:${toString ports.ssh} ${h.hostKey}
  '') cfg.shellHosts));
in
{
  options.smind.hm.tsnetForward = {
    enable = lib.mkEnableOption "an unprivileged tsnet node with local TCP and UDP forwards";
    hostname = lib.mkOption {
      type = lib.types.str;
      description = "Node name in the tailnet.";
    };
    stateDir = lib.mkOption {
      type = lib.types.str;
      default = "${config.home.homeDirectory}/.local/state/tsnet-forward";
      description = "Where the node identity and state persist.";
    };
    authKeyFile = lib.mkOption {
      type = lib.types.str;
      default = "${config.home.homeDirectory}/.config/tsnet-forward.key";
      description = "Auth key used for the first login only; delete it once the node is enrolled.";
    };
    tcp = lib.mkOption {
      type = lib.types.attrsOf forwardType;
      default = { };
      description = "TCP forwards.";
    };
    udp = lib.mkOption {
      type = lib.types.attrsOf forwardType;
      default = { };
      description = "UDP forwards.";
    };
    exposeTcp = lib.mkOption {
      type = lib.types.attrsOf exposeTcpType;
      default = { };
      description = "TCP ports exposed to the tailnet.";
    };
    httpsOrigin = lib.mkOption {
      type = lib.types.attrsOf httpsOriginType;
      default = { };
      description = ''
        Loopback HTTP ports whose requests go as HTTPS to a server name
        through the tailnet. Only processes of this account may connect.
        Linux only.
      '';
    };
    exposeUdp = lib.mkOption {
      type = lib.types.attrsOf exposeType;
      default = { };
      description = "UDP ports exposed to the tailnet.";
    };

    shellPorts = {
      ssh = lib.mkOption {
        type = lib.types.port;
        default = 22122;
        description = "Local port of each shell host's SSH forward.";
      };
      et = lib.mkOption {
        type = lib.types.port;
        default = 22123;
        description = "Local port of each shell host's Eternal Terminal forward (`et ALIAS:PORT`).";
      };
      tsshd = lib.mkOption {
        type = portRangeType;
        default = import ../../lib/tsshd-ports.nix;
        description = "UDP ports forwarded to remote tsshd servers; above the kernel's ephemeral range.";
      };
      exposeTsshd = lib.mkOption {
        type = portRangeType;
        default = ports.tsshd;
        defaultText = lib.literalExpression "config.smind.hm.tsnetForward.shellPorts.tsshd";
        description = "UDP ports exposed for the local tsshd, if different from the forwarded ports.";
      };
      mosh = lib.mkOption {
        type = portRangeType;
        default = { from = 60000; to = 60009; };
        description = "UDP ports of mosh-server (`mosh -p FROM:TO ALIAS`), forwarded and exposed alike.";
      };
    };
    shellHosts = lib.mkOption {
      type = lib.types.attrsOf shellHostType;
      default = { };
      description = "Tailnet hosts reached over SSH, ET, tssh and mosh; each name becomes an SSH alias.";
    };
    exitNode = lib.mkEnableOption ''
      offering this node as an exit node of its tailnet. It carries TCP and
      UDP (UDP through a patch to tsnet), not ICMP, and relays to the public
      addresses the host reaches; Tailscale withholds private ranges and the
      host's own LANs (see exitNodePrivateRanges). The tailnet admin must
      approve the exit routes. Turning it off withdraws the advertisement'';
    exitNodePrivateRanges = lib.mkEnableOption ''
      carrying the IPv4 private ranges (10.0.0.0/8, 172.16.0.0/12,
      192.168.0.0/16) and the Tailscale ranges (100.64.0.0/10,
      fd7a:115c:a1e0::/48) through the exit node too, so its clients reach the
      private networks and the other tailnets the host routes into (corporate
      VPNs and the like). Tailscale strips them from an exit node's default
      route; a patch to the Tailscale built into tsnet-forward keeps them. The
      host's own LANs stay excluded. Every tailnet uses the same Tailscale
      ranges, so an address that is also a node of the client's own tailnet
      goes to that node, not through the exit node. Needs exitNode'';
    advertiseRoutes = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [ "10.4.0.0/15" ];
      description = ''
        Subnet routes (CIDR, not a default route) offered to the tailnet and
        relayed (TCP and UDP) through the host network. By default Tailscale
        strips the IPv4 private ranges (RFC 1918) from its default exit routes.
        `exitNodePrivateRanges` keeps those and the Tailscale ranges in the
        exit routes, subject to the exclusions documented on that option.
        The tailnet admin approves the routes, and clients use them only
        with --accept-routes.
      '';
    };
    exposeShell = lib.mkEnableOption ''
      serving SSH (port 22), Eternal Terminal (2022), tsshd and mosh
      (shellPorts) on this node, forwarded to 127.0.0.1'';
    shellServer = lib.mkOption {
      type = lib.types.enum [ "managed" "existing" ];
      default = "managed";
      description = ''
        How exposeShell provides the shell tools and Eternal Terminal server.
        Managed installs the tools and starts a per-user etserver. Existing
        relies on the host's tools and etserver already listening on port 2022.
        Both modes rely on the host's SSH server.
      '';
    };
  };

  config = lib.mkIf cfg.enable (lib.mkMerge [
    {
      assertions = [{
        assertion = cfg.exitNodePrivateRanges -> cfg.exitNode;
        message = "smind.hm.tsnetForward.exitNodePrivateRanges needs exitNode.";
      }];
      systemd.user.services.tsnet-forward = {
        Unit = {
          Description = "Userspace Tailscale node ${cfg.hostname} with loopback forwards";
          Wants = [ "network-online.target" ];
          After = [ "network-online.target" ];
        };
        Service = {
          ExecStart = lib.concatStringsSep " " ([
            "${package}/bin/tsnet-forward"
            "-dir ${lib.escapeShellArg cfg.stateDir}"
            "-hostname ${lib.escapeShellArg cfg.hostname}"
            "-auth-key-file ${lib.escapeShellArg cfg.authKeyFile}"
          ] ++ lib.optional cfg.exitNode "-exit-node"
            ++ lib.optional cfg.exitNodePrivateRanges "-exit-node-private-ranges"
            ++ map (route: "-advertise-route ${route}") cfg.advertiseRoutes
            ++ forwardArgs "tcp" cfg.tcp ++ forwardArgs "udp" cfg.udp
            ++ exposeArgs "expose-tcp" cfg.exposeTcp ++ exposeArgs "expose-udp" cfg.exposeUdp
            ++ allowFromArgs cfg.exposeTcp ++ httpsOriginArgs cfg.httpsOrigin);
          Restart = "on-failure";
          RestartSec = 10;
          UMask = "0077";
          NoNewPrivileges = true;
        };
        Install.WantedBy = [ "default.target" ];
      };
    }

    (lib.mkIf (cfg.shellHosts != { }) {
      smind.hm.tsnetForward = {
        tcp = lib.concatMapAttrs (alias: h: {
          "${alias}-ssh" = { listenAddress = h.loopback; listenPort = ports.ssh; target = "${h.address}:22"; };
          "${alias}-et" = { listenAddress = h.loopback; listenPort = ports.et; target = "${h.address}:${toString h.etPort}"; };
        }) cfg.shellHosts;
        udp = lib.concatMapAttrs (alias: h: lib.listToAttrs (map (port: lib.nameValuePair "${alias}-${toString port}" {
          listenAddress = h.loopback;
          listenPort = port;
          target = "${h.address}:${toString port}";
        }) shellUdpPorts)) cfg.shellHosts;
      };
      programs.ssh.settings = lib.mapAttrs (alias: h: {
        HostName = h.loopback;
        Port = ports.ssh;
        User = h.user;
        HostKeyAlias = alias;
        # tssh ignores HostKeyAlias, hence also the [loopback]:port entries.
        UserKnownHostsFile = "${shellKnownHosts}";
        StrictHostKeyChecking = "yes";
        ForwardAgent = "no";
        ForwardX11 = "no";
        # Read by tssh only; OpenSSH ignores comments.
        "#!! TsshdPort" = "${toString ports.tsshd.from}-${toString ports.tsshd.to}";
      }) cfg.shellHosts;
    })

    (lib.mkIf cfg.exposeShell {
      smind.hm.tsnetForward = {
        exposeTcp = {
          ssh = { port = 22; target = "127.0.0.1:22"; };
          et = { port = 2022; target = "127.0.0.1:2022"; };
        };
        exposeUdp = lib.listToAttrs (map (port: lib.nameValuePair "udp-${toString port}" {
          inherit port;
          target = "127.0.0.1:${toString port}";
        }) (range ports.exposeTsshd ++ range ports.mosh));
      };
    })

    (lib.mkIf (cfg.exposeShell && cfg.shellServer == "managed") {
      # tsshd, etterminal and mosh-server are started over SSH and must be on
      # the login PATH.
      home.packages = [ pkgs.eternal-terminal pkgs.tsshd pkgs.mosh ];
      systemd.user.services.etserver = {
        Unit.Description = "Eternal Terminal server on 127.0.0.1:2022";
        Service = {
          ExecStart = "${pkgs.eternal-terminal}/bin/etserver --port 2022 --bindip 127.0.0.1";
          Restart = "on-failure";
          RestartSec = 5;
        };
        Install.WantedBy = [ "default.target" ];
      };
    })
  ]);
}
