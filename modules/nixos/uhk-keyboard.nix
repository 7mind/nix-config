{ pkgs, lib, config, ... }: {
  options = {
    smind.hw.uhk-keyboard.enable = lib.mkEnableOption "Ultimate Hacking Keyboard support";
  };

  config = lib.mkIf config.smind.hw.uhk-keyboard.enable {
    # The affected nixpkgs pin references a withdrawn 11.0.1 AppImage.
    nixpkgs.overlays = [
      (final: prev: {
        uhk-agent =
          if prev.uhk-agent.version == "11.0.1" then
            final.callPackage ../../pkg/uhk-agent/11.0.0.nix { }
          else
            prev.uhk-agent;
      })
    ];

    services.udev = {
      packages = with pkgs; [ uhk-udev-rules ];
    };

    # SmartMacroCopy store-write workaround removed: upstream
    # UltimateHackingKeyboard/agent#3024 (chmod -R +w around the doc copies)
    # landed in the packaged v11.0.0, so the substituteInPlace patch and the
    # launch wrapper are obsolete.
    environment.systemPackages = [
      pkgs.uhk-agent
    ];

    hardware = {
      keyboard.uhk.enable = true;
    };
  };

}
