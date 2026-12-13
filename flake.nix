{
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

    hyprwhspr = {
      url = "github:goodroot/hyprwhspr/v1.58.2";
      flake = false;
    };

    flake-utils.url = "github:numtide/flake-utils";

    ponygirls = {
      url = "github:7mind/ponygirls";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.flake-utils.follows = "flake-utils";
    };

    f4 = {
      url = "github:unxed/f4";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.home-manager.follows = "home-manager";
    };

    lanzaboote.url = "github:nix-community/lanzaboote";
    lanzaboote.inputs.nixpkgs.follows = "nixpkgs";

    crane.url = "github:ipetkov/crane";
    rust-overlay.url = "github:oxalica/rust-overlay";
    rust-overlay.inputs.nixpkgs.follows = "nixpkgs";

    mqtt-controller = {
      url = "github:pshirshov/mqtt-controller";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.crane.follows = "crane";
      inputs.rust-overlay.follows = "rust-overlay";
    };

    home-manager.url = "github:nix-community/home-manager";
    home-manager.inputs.nixpkgs.follows = "nixpkgs";

    # Its upstream module imports are tied to the release's nixpkgs revision.
    system-manager.url = "github:numtide/system-manager/v1.1.0";

    nix-vscode-extensions.url = "github:nix-community/nix-vscode-extensions";
    nix-vscode-extensions.inputs.nixpkgs.follows = "nixpkgs";

    agenix = {
      url = "github:ryantm/agenix";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    agenix-rekey = {
      url = "github:oddlama/agenix-rekey";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    pylontech = {
      url = "github:pshirshov/mqtt-pylontech";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.flake-utils.follows = "flake-utils";
    };

    qendercore-adapter = {
      url = "github:pshirshov/mqtt-qendercore";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.flake-utils.follows = "flake-utils";
    };

    mqtt-spc = {
      url = "github:pshirshov/mqtt-spc";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    nix-apple-fonts = {
      # Fork of braindefender/nix-apple-fonts fixing evaluation against nixpkgs
      # >= 25.11 (removed lib.fold, reached via snowfall-lib). Upstream PR:
      # https://github.com/braindefender/nix-apple-fonts/pull/1 — switch back once merged.
      url = "github:autopeasant/nix-apple-fonts";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    darwin = {
      url = "github:nix-darwin/nix-darwin/master"; # master for nixpkgs-unstable
      inputs.nixpkgs.follows = "nixpkgs";
    };

    # https://github.com/LnL7/nix-darwin/issues/214
    mac-app-util = {
      url = "github:hraban/mac-app-util";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.flake-utils.follows = "flake-utils";
    };

    vicinae-extensions = {
      url = "github:vicinaehq/extensions";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    browservice = {
      url = "github:pshirshov/browservice";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    plasma-manager = {
      url = "github:pjones/plasma-manager";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.home-manager.follows = "home-manager";
    };

    kanata-switcher = {
      url = "github:7mind/kanata-switcher/main";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.rust-overlay.follows = "rust-overlay";
    };

    classic-app-switcher = {
      url = "github:neko-kai/classic-app-switcher";
      flake = false;
    };

    dash-it = {
      url = "github:neko-kai/dash-it";
      flake = false;
    };

    touchpad-gesture-customization-app-expose = {
      url = "github:7mind/touchpad-gesture-customization-app-expose";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.flake-utils.follows = "flake-utils";
    };

    noctalia = {
      url = "github:noctalia-dev/noctalia-shell";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    niri = {
      url = "github:sodiboo/niri-flake";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    # Keep develop for platform fixes newer than the August 2026 release.
    nixos-raspberrypi.url = "github:nvmd/nixos-raspberrypi/develop";

    fractal = {
      url = "git+https://gitlab.gnome.org/pshirshov/fractal.git?ref=wip/full-patchset";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    # Resilient WAN-bonding tunnel with adaptive FEC, used by modules/nixos/wanbond.nix.
    wanbond = {
      url = "github:7mind/wanbond/main";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.flake-utils.follows = "flake-utils";
    };
  };

  outputs = inputs:
    let
      bandwhich = ./modules/system-manager/bandwhich.nix;
    in
    (import ./lib/mk-flake.nix inputs.self.outPath {
      inherit inputs;
      self = inputs.self;
    }) // {
      systemManagerModules.bandwhich = bandwhich;
      systemConfigs.ubuntu-bandwhich = inputs.system-manager.lib.makeSystemConfig {
        modules = [
          bandwhich
          ({ lib, ... }: {
            nixpkgs.hostPlatform = "x86_64-linux";
            smind.bandwhich.captureGroup = "pavel";
            nix.enable = false;
            services.userborn.enable = false;
            security.wrappers.mount.enable = false;
            security.wrappers.umount.enable = false;
            system-manager.preActivationAssertions.osVersion.script = lib.mkForce ''
              unset ID
              source /etc/os-release
              if [[ ''${ID-} != ubuntu ]]; then
                echo 'The ubuntu-bandwhich profile is only for Ubuntu.' >&2
                exit 1
              fi
            '';
          })
        ];
      };
    };
}
