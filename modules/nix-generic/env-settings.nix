{ config, lib, pkgs, cfg-meta, inputs, ... }:

let
  tsshdPorts = import ../../lib/tsshd-ports.nix;
in
{
  options = {
    smind.environment.sane-defaults.enable = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Enable sane environment defaults";
    };

    smind.environment.all-docs.enable = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Enable full documentation generation";
    };

    smind.environment.fileManagers = lib.genAttrs [ "mc" "far2l" "f4" ] (name: {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Install ${name}";
      };
    });
  };

  config = lib.mkMerge [
    {
      environment.systemPackages = with pkgs;
        lib.optional config.smind.environment.fileManagers.mc.enable mc
        ++ lib.optional config.smind.environment.fileManagers.far2l.enable
          (if config.smind.isDesktop then far2l else far2l-noui)
        ++ lib.optional config.smind.environment.fileManagers.f4.enable
          (if config.smind.isDesktop then
            inputs.f4.packages.${pkgs.stdenv.hostPlatform.system}.f4-gui
          else
            inputs.f4.packages.${pkgs.stdenv.hostPlatform.system}.f4-tty);
    }
    (lib.mkIf config.smind.environment.sane-defaults.enable {

    documentation = lib.mkIf config.smind.environment.all-docs.enable
      {
        man.enable = true;
        info.enable = true;
        doc.enable = true;
      } // (if cfg-meta.isLinux then {
      nixos.enable = true;
      dev.enable = true;
    } else { });

    programs = {
      # tssh reads #!! directives; OpenSSH ignores them as comments.
      ssh.extraConfig = lib.mkAfter ''
        Host *
          #!! UdpMode yes
          #!! TsshdPort ${toString tsshdPorts.from}-${toString tsshdPorts.to}
          # Keep QUIC handshakes within a 1280-byte IPv6 tunnel MTU.
          #!! UdpMTU 1200
      '';
    } // lib.optionalAttrs cfg-meta.isLinux {
      mtr.enable = true;
      trippy.enable = true;
    };

    environment.systemPackages = with pkgs; [
      flurry
      nnn

      nano

      wget
      curl
      rsync
      ipcalc

      trippy
      mtr
      nmap
      rustscan

      bind.dnsutils
      tcpdump
      whois
      wakelan
      miniupnpc
      ookla-speedtest
      iperf
      wireguard-tools
      rsync

      trzsz-ssh
      # et client for Eternal Terminal (telemetry compiled out via the shared
      # overlay; etserver runs from modules/nixos/ssh.nix alongside tsshd).
      eternal-terminal

      file
      ncdu
      dust
      diskbloom
      tree
      lsd
      rename
      ripgrep
      fd

      htop
      btop
      bottom
      zenith
      bandwhich

      tmux
      zellij
      lsix # show thumbnails in the terminal
      qrencode
      spacer
      viddy
      tealdeer

      unar
      zip
      unzip
      p7zip

      killall
      coreutils
      parallel

      pv
      gnused
      sd
      mdcat
      bat

      age
      gnupg

      stress
      hyperfine
    ] ++ (if cfg-meta.isLinux then with pkgs; [
      radvd
    ] else [ ]);
    })
  ];
}
