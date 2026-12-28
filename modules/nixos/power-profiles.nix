{ config, lib, pkgs, ... }:

let
  cfg = config.smind.power-management;

  powerProfileSwitch = import ../../pkg/power-profile-switch {
    inherit pkgs lib;
    profileOnAC = cfg.profileOnAC;
    profileOnBattery = cfg.profileOnBattery;
    minWatts = cfg.acChargerMinWatts;
  };
in
{
  options.smind.power-management = {
    autoSwitch = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Automatically switch power profiles on AC plug/unplug events";
    };

    profileOnAC = lib.mkOption {
      type = lib.types.enum [ "power-saver" "balanced" "performance" ];
      default = "performance";
      description = "Power profile to use when on AC power";
    };

    profileOnBattery = lib.mkOption {
      type = lib.types.enum [ "power-saver" "balanced" "performance" ];
      default = "power-saver";
      description = "Power profile to use when on battery";
    };

    acChargerMinWatts = lib.mkOption {
      type = lib.types.nullOr lib.types.ints.positive;
      default = null;
      example = 60;
      description = ''
        When null (default), profileOnAC is selected whenever any Mains adapter
        is online (legacy behavior).

        When set to a wattage, the USB-PD charger policy is used instead:
        profileOnAC is selected only when a connected USB-PD source advertises
        `unconstrained_power = 1` (a mains wall charger, not a battery-powered
        powerbank) AND its maximum advertised power is at least this many watts;
        otherwise profileOnBattery. This keeps the machine on power-saver when
        running off a powerbank (any wattage) or a weak charger.

        Requires a USB-PD machine exposing /sys/class/usb_power_delivery
        (e.g. Framework laptops). Note: USB-PD does not let us tell a *native*
        charger from any other mains wall charger — identity is not advertised —
        so "unconstrained mains source ≥ N watts" is the finest available cut.
      '';
    };
  };

  config = lib.mkMerge [
    (lib.mkIf cfg.enable {
      services.power-profiles-daemon.enable = true;
    })

    (lib.mkIf (cfg.enable && cfg.autoSwitch) {
      services.udev.extraRules = ''
        SUBSYSTEM=="power_supply", ATTR{type}=="Mains", ACTION=="add|change", RUN+="${pkgs.systemd}/bin/systemctl restart --no-block power-profile-switch.service"
        SUBSYSTEM=="power_supply", ATTR{type}=="USB", ACTION=="add|change", RUN+="${pkgs.systemd}/bin/systemctl restart --no-block power-profile-switch.service"
      '';

      systemd.services.power-profile-switch = {
        description = "Switch power profile based on AC status";
        after = [ "power-profiles-daemon.service" ];
        wants = [ "power-profiles-daemon.service" ];
        unitConfig.StartLimitIntervalSec = 0;
        serviceConfig = {
          Type = "oneshot";
          ExecStart = powerProfileSwitch.setProfile;
        };
      };
    })

    (lib.mkIf (cfg.enable && (cfg.autoSwitch || cfg.profileOnAC == cfg.profileOnBattery)) {
      systemd.services.power-profile-boot = {
        description = "Set power profile based on AC status at boot";
        wantedBy = [ "power-profiles-daemon.service" ];
        partOf = [ "power-profiles-daemon.service" ];
        after = [ "power-profiles-daemon.service" ];
        wants = [ "power-profiles-daemon.service" ];
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
          ExecStart =
            if cfg.autoSwitch then
              powerProfileSwitch.setProfile
            else
              "${pkgs.power-profiles-daemon}/bin/powerprofilesctl set ${cfg.profileOnAC}";
        };
      };
    })
  ];
}
