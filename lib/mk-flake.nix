publicRoot: { inputs, self, privateRoot ? null }:
let
  globals = import ../globals.nix { inherit publicRoot privateRoot; };
  hosts-public = import ../hosts.nix;
  hosts-private = globals.importPrivate "hosts.nix" (
    { ... }: {
      nixos = [ ];
      darwin = [ ];
    }
  );
  builders = {
    make-nixos-x86_64 = globals.make-nixos-x86_64 {
      inherit inputs;
      inherit self;
    };
    make-nixos-aarch64 = globals.make-nixos-aarch64 {
      inherit inputs;
      inherit self;
    };
    make-darwin-aarch64 = globals.make-darwin-aarch64 {
      inherit inputs;
      inherit self;
    };
    make-home = globals.make-home {
      inherit inputs self;
    };
  };
  homes = (hosts-public builders).home ++ ((hosts-private builders).home or [ ]);
in
{
  inherit globals; # this makes this flake reusable by other flakes

  lib.mkFlake = import ./mk-flake.nix publicRoot;

  nixosConfigurations = builtins.listToAttrs (
    (hosts-public builders).nixos ++ (hosts-private builders).nixos
  );

  darwinConfigurations = builtins.listToAttrs (
    (hosts-public builders).darwin ++ (hosts-private builders).darwin
  );

  homeConfigurations = builtins.listToAttrs homes;

  homeMeta = builtins.listToAttrs (map (home: {
    inherit (home) name;
    value = { inherit (home) hostname username platform; };
  }) homes);

  secretctlTargets = import ./secretctl-targets.nix { lib = inputs.nixpkgs.lib; flake = self; };
  secretctlAudit = import ./secretctl-audit.nix { lib = inputs.nixpkgs.lib; flake = self; };

  agenix-rekey = inputs.agenix-rekey.configure {
    userFlake = self;
    nixosConfigurations = self.nixosConfigurations // self.darwinConfigurations;
    homeConfigurations = inputs.nixpkgs.lib.filterAttrs
      (_: home: home.config.age.enable && !(home.config.smind.hm.age.runtimeOnly or false) && builtins.any
        (secret: secret.rekeyFile != null) (builtins.attrValues home.config.age.secrets))
      self.homeConfigurations;
  };

  agenix-rekey-homes = builtins.mapAttrs
    (
      name: home:
        inputs.agenix-rekey.configure {
          userFlake = self;
          homeConfigurations = { ${name} = home; };
        }
    )
    self.homeConfigurations;

  agenix-rekey-hosts = builtins.mapAttrs
    (
      name: _:
        inputs.agenix-rekey.configure {
          userFlake = self;
          nixosConfigurations = {
            ${name} = (self.nixosConfigurations // self.darwinConfigurations).${name};
          };
        }
    )
    (self.nixosConfigurations // self.darwinConfigurations);

  hostMeta =
    let
      allConfigs = self.nixosConfigurations // self.darwinConfigurations;
      extractMeta =
        name: cfg:
        let
          config = cfg.config;
          smindHost = config.smind.host;
        in
        {
          platform = if builtins.hasAttr name self.darwinConfigurations then "darwin" else "linux";
          group = smindHost.group;
          fqn = smindHost.fqn;
          owner = smindHost.owner;
        };
    in
    builtins.mapAttrs extractMeta allConfigs;
}
// inputs.flake-utils.lib.eachSystem [
  "x86_64-linux"
  "aarch64-linux"
  "aarch64-darwin"
] (
  system:
  let
    privateOutputs =
      (globals.importPrivate "flake-outputs.nix" (_: {
        overlays = [ ];
        packages = { };
        checks = { };
      }))
        { inherit pkgs; publicRoot = (globals.pathsFor self).root; };
    pkgs = import inputs.nixpkgs {
      localSystem = system;
      config = {
        allowUnfreePredicate = package: inputs.nixpkgs.lib.getName package == "jabracli";
      };
      overlays = [
        inputs.agenix-rekey.overlays.default
        (import ../pkg/openlinkhub/overlay.nix)
        (final: _: { flurry = final.callPackage ../pkg/flurry/package.nix { }; })
        (final: prev: {
          age-plugin-tpm =
            let
              plugin = prev.age-plugin-tpm;
            in
            if plugin.version == "1.0.1" && plugin.meta.broken && final.lib.versionAtLeast final.age.version "1.4" then
              # Drop once nixpkgs ships the compatible plugin: https://github.com/Foxboron/age-plugin-tpm/pull/52
              plugin.overrideAttrs (old: {
                patches = (old.patches or [ ]) ++ [
                  (final.fetchurl {
                    url = "https://github.com/Foxboron/age-plugin-tpm/commit/d2dba4cc6fc57888c645abe81d27bc53b56df8b9.patch";
                    hash = "sha256-rjhdvlGqhRTTS6WjN7T2q+vFAOwfRaHhlT3fdz5HDiQ=";
                  })
                ];
                vendorHash = "sha256-3mowMNt8brgxyxagoDRZpO2CFlyG2FbyPhTXnWBbWmU=";
                meta = old.meta // { broken = false; };
              })
            else plugin;
        })
      ]
      ++ privateOutputs.overlays;
    };
    setup = pkgs.callPackage ../pkg/setup { };
    secretctl = pkgs.callPackage ../pkg/secretctl { };
  in
  {
    inherit pkgs;
    packages = {
      flurry = pkgs.flurry;
      home-manager-cli = inputs.home-manager.packages.${system}.default;
      inherit setup secretctl;
    }
    // pkgs.lib.optionalAttrs pkgs.stdenv.hostPlatform.isLinux {
      caddy-route53 = pkgs.callPackage ../pkg/caddy-route53 { };
      jabridge = pkgs.callPackage ../pkg/jabridge/package.nix { };
      tsnet-forward = pkgs.callPackage ../pkg/tsnet-forward { };
    }
    // pkgs.lib.optionalAttrs (pkgs.stdenv.hostPlatform.isLinux && inputs ? system-manager) {
      # Use the release's CLI, not the older one in its nixpkgs package set.
      system-manager-cli = (import inputs.system-manager.inputs.nixpkgs {
        inherit system;
        overlays = [ inputs.system-manager.overlays.default ];
      }).system-manager;
    }
    // pkgs.lib.optionalAttrs (system == "x86_64-linux") {
      gnome-shell-unfreeze = pkgs.callPackage ../pkg/gnome-shell-unfreeze { };
      hyprwhspr = pkgs.callPackage ../pkg/hyprwhspr { src = inputs.hyprwhspr; };
      jabracli = pkgs.callPackage ../pkg/jabracli/package.nix { };
    }
    // privateOutputs.packages;
    checks = {
      flurry = pkgs.flurry;
      flurry-default-packages = import ../tests/flurry.nix {
        inherit pkgs inputs;
        packages = self.packages;
      };
      tmux-status = import ../tests/tmux-status.nix { inherit pkgs; };
      tmux-disk-view = import ../tests/tmux-disk-view.nix { inherit pkgs; };
      setup = pkgs.callPackage ../pkg/setup/tests { inherit setup; };
      secretctl = pkgs.callPackage ../pkg/secretctl/test.nix { };
    }
    // pkgs.lib.optionalAttrs (system == "x86_64-linux" && self ? systemConfigs.ubuntu-bandwhich) {
      bandwhich-system-profile = self.systemConfigs.ubuntu-bandwhich;
    } // inputs.nixpkgs.lib.optionalAttrs
        (builtins.elem system [
          "x86_64-linux"
          "aarch64-linux"
        ])
        (

      {
            home-configurations =
              let
                capabilities = import ../tests/home-host-capabilities.nix {
                  inherit pkgs;
                  lib = pkgs.lib;
                  profiles = globals.importPrivate "tests/home-host-capabilities.nix" [ ];
                };
                contexts = import ../tests/home-context.nix { flake = self; inherit privateRoot; };
                explicitModules = import ../tests/home-from-modules.nix { flake = self; };
                darwinModules = import ../tests/home-from-modules-darwin.nix { flake = self; };
                credentials = import ../tests/dev-llm-credentials.nix { flake = self; };
                unifiedServices = import ../tests/unified-services.nix { flake = self; };
              in
              assert builtins.deepSeq [ capabilities contexts explicitModules darwinModules credentials unifiedServices ] true;
              pkgs.runCommand "home-configurations" { } "touch $out";
            home-shell = import ../tests/home-shell.nix { inherit pkgs; home-manager = inputs.home-manager; };
            home-ssh = import ../tests/home-ssh.nix { inherit pkgs; home-manager = inputs.home-manager; };
            tsnet-forward = import ../tests/tsnet-forward.nix { inherit pkgs inputs; };
            nix-access-tokens = import ../tests/nix-access-tokens.nix { inherit pkgs; home-manager = inputs.home-manager; };
            gnome-extensions = import ../tests/gnome-extensions.nix { inherit pkgs inputs; home-manager = inputs.home-manager; };
            gnome-extension-refresh = import ../tests/gnome-extension-refresh.nix { inherit pkgs; };
            nslaunch-gnome = import ../tests/nslaunch-gnome.nix { inherit pkgs; };
            nslaunch-wireguard = import ../tests/nslaunch-wireguard.nix { inherit pkgs; };
            nslaunch-permissions = import ../tests/nslaunch-permissions.nix { inherit pkgs; };
            nslaunch-portals = import ../tests/nslaunch-portals.nix { inherit pkgs; };
            nslaunch-dynamic = import ../tests/nslaunch-dynamic.nix { inherit pkgs; };
            font-coverage = import ../tests/font-coverage.nix { inherit pkgs; };
            gnome-mouse = import ../tests/gnome-mouse.nix { inherit pkgs; };
            gnome-auto-suspend = import ../tests/gnome-auto-suspend.nix { inherit pkgs; };
            power-profiles = import ../tests/power-profiles.nix { inherit pkgs; };
            age-owner-secrets = import ../tests/age-owner-secrets.nix { inherit pkgs; };
            netbird = import ../tests/netbird.nix { inherit pkgs; };
            brave-netbird-tools = pkgs.runCommand "brave-netbird-tools-tests" {
              nativeBuildInputs = [ pkgs.python3 pkgs.openssl ];
            } ''
              mkdir -p pkg/nslaunch tests
              cp ${../pkg/nslaunch/brave-profile-ca-import.py} pkg/nslaunch/brave-profile-ca-import.py
              cp ${../pkg/nslaunch/chromium-profile-migrate.py} pkg/nslaunch/chromium-profile-migrate.py
              cp ${../pkg/nslaunch/netbird-network-policy.py} pkg/nslaunch/netbird-network-policy.py
              cp ${../pkg/nslaunch/tailscale-control.py} pkg/nslaunch/tailscale-control.py
              cp ${../pkg/nslaunch/dynamicd.py} pkg/nslaunch/dynamicd.py
              cp ${../pkg/nslaunch/ssh_tunnel.py} pkg/nslaunch/ssh_tunnel.py
              cp ${../pkg/nslaunch/nslaunch_state.py} pkg/nslaunch/nslaunch_state.py
              cp ${../pkg/nslaunch/nslaunch_status.py} pkg/nslaunch/nslaunch_status.py
              cp ${../pkg/nslaunch/desktop_links.py} pkg/nslaunch/desktop_links.py
              cp ${../pkg/nslaunch/manager.py} pkg/nslaunch/manager.py
              cp ${../tests/brave-profile-ca-managed-test.py} tests/brave-profile-ca-managed-test.py
              cp ${../tests/brave-profile-migrate-test.py} tests/brave-profile-migrate-test.py
              cp ${../tests/netbird-network-policy-test.py} tests/netbird-network-policy-test.py
              cp ${../tests/nslaunch-tailscale-control-test.py} tests/nslaunch-tailscale-control-test.py
              cp ${../tests/nslaunch-dynamic-test.py} tests/nslaunch-dynamic-test.py
              python3 tests/brave-profile-ca-managed-test.py
              python3 tests/brave-profile-migrate-test.py
              python3 tests/netbird-network-policy-test.py
              python3 tests/nslaunch-tailscale-control-test.py
              python3 tests/nslaunch-dynamic-test.py
              touch "$out"
            '';
            brave-netbird = import ../tests/brave-netbird.nix { inherit pkgs; resolved = false; };
            brave-netbird-resolved = import ../tests/brave-netbird.nix { inherit pkgs; resolved = true; };
            brave-netbird-login = import ../tests/brave-netbird-login.nix { inherit pkgs; };
            brave-tailscale = import ../tests/brave-tailscale.nix { inherit pkgs; resolved = false; };
            brave-tailscale-resolved = import ../tests/brave-tailscale.nix { inherit pkgs; resolved = true; };
            promoted-core = import ../tests/promoted-core.nix { inherit pkgs; };
            promoted-mosquitto = import ../tests/promoted-mosquitto.nix { inherit pkgs; };
            llama-swap = import ../tests/llama-swap.nix { inherit pkgs inputs; };
            asterisk-linphone-fallback = import ../tests/asterisk-linphone-fallback.nix { inherit pkgs; };
            flexisip-file-transfer = import ../tests/flexisip.nix { inherit pkgs; };
            flexisip-file-transfer-go = import ../tests/flexisip.nix { inherit pkgs; backend = "go"; };
            linphone-file-transfer = pkgs.callPackage ../pkg/linphone-file-transfer { };
            openlinkhub = import ../tests/openlinkhub.nix { inherit pkgs; };
            resock = pkgs.callPackage ../pkg/resock/default.nix { };
            jabridge = self.packages.${system}.jabridge;
            jabridge-desktops = import ../tests/jabridge.nix {
              inherit pkgs inputs;
              packages = self.packages;
            };
            home-manager-persistence = import ../tests/home-manager-persistence.nix { inherit pkgs; flake = self; };
            home-age = import ../tests/home-age.nix { inherit pkgs; flake = self; };
            home-age-runtime = import ../tests/home-age-runtime.nix { inherit pkgs; flake = self; };
            home-switch-sudo = pkgs.runCommand "home-switch-sudo-test" {
              nativeBuildInputs = [ pkgs.bash pkgs.nix pkgs.python3 ];
              NIX_CONFIG_SOURCE = ../.;
            } ''
              python3 ${../tests/home-switch-sudo-test.py} -v
              touch $out
            '';
            searxng = import ../tests/searxng.nix { inherit pkgs; };
            dev-llm-plugins = import ../tests/dev-llm-plugins.nix { flake = self; inherit pkgs; };
          }
          // pkgs.lib.optionalAttrs (system == "x86_64-linux") {
            brave-profile-ca = import ../tests/brave-profile-ca.nix { inherit pkgs; };
            hyprwhspr = import ../tests/hyprwhspr.nix {
              inherit pkgs;
              package = self.packages.${system}.hyprwhspr;
            };
          }
          // pkgs.lib.optionalAttrs (privateRoot != null) {
            switch-hm = pkgs.runCommand "switch-hm-test" {
              nativeBuildInputs = [ pkgs.bash pkgs.git pkgs.python3 pkgs.jq ]
                ++ pkgs.lib.optionals pkgs.stdenv.hostPlatform.isLinux [ pkgs.util-linux ];
            } ''
              mkdir -p checkout/tests
              cp ${privateRoot}/switch-hm checkout/switch-hm
              chmod +x checkout/switch-hm
              patchShebangs checkout/switch-hm
              cp ${privateRoot}/tests/switch-hm-test.py checkout/tests/switch-hm-test.py
              cp ${privateRoot}/setup checkout/setup
              cp ${privateRoot}/verify-configs checkout/verify-configs
              cp ${privateRoot}/verify-kanata-configs checkout/verify-kanata-configs
              cp ${privateRoot}/edit-secret checkout/edit-secret
              cp ${privateRoot}/update-masterkeys checkout/update-masterkeys
              cp ${privateRoot}/takeover-host checkout/takeover-host
              cp ${privateRoot}/switch checkout/switch
              cp ${privateRoot}/switch-darwin checkout/switch-darwin
              chmod +x checkout/{setup,verify-configs,verify-kanata-configs,edit-secret,update-masterkeys,takeover-host,switch,switch-darwin}
              patchShebangs checkout
              cp ${privateRoot}/tests/flake-root-test.py checkout/tests/flake-root-test.py
              python3 checkout/tests/switch-hm-test.py -v
              python3 checkout/tests/flake-root-test.py -v
              touch $out
            '';
          }
          // privateOutputs.checks
        );
    devShells.default = pkgs.mkShellNoCC {
      shellHook = ''
        export NIX_CONFIG_DEV_SHELL=1
        export NIX_CONFIG_SECRETCTL=${secretctl}/bin/secretctl
        # agenix edit runs under `set -u` and requires EDITOR. Keep a
        # user-chosen editor; otherwise use a store-pinned vim, for which
        # agenix disables swap/undo/viminfo files holding the plaintext.
        if [ -z "''${EDITOR:-}" ]; then
          export EDITOR=${pkgs.vim}/bin/vim
        fi
      '';
      packages = with pkgs; [
        agenix-rekey
        secretctl
        (callPackage ../pkg/resock/default.nix { })
        age
        age-plugin-tpm
        jq
        nixfmt
        qrencode
        wireguard-tools
        # inputs.json2nix.packages."${system}".json2nix
      ] ++ lib.optionals stdenv.hostPlatform.isLinux [ util-linux ];
    };
  }
)
