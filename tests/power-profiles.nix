{ pkgs }:
let
  lib = pkgs.lib;
  evalPower = settings: (lib.evalModules {
    modules = [
      {
        options = {
          smind.power-management.enable = lib.mkEnableOption "power management";
          services.power-profiles-daemon.enable = lib.mkEnableOption "power-profiles-daemon";
          services.udev.extraRules = lib.mkOption {
            type = lib.types.lines;
            default = "";
          };
          systemd.services = lib.mkOption {
            type = lib.types.attrsOf lib.types.attrs;
            default = { };
          };
        };
      }
      ../modules/nixos/power-profiles.nix
      {
        _module.args = { inherit pkgs; };
        smind.power-management.enable = true;
      }
      settings
    ];
  }).config;

  defaultCfg = evalPower { };
  staticPowerSaverCfg = evalPower {
    smind.power-management = {
      autoSwitch = false;
      profileOnAC = "power-saver";
      profileOnBattery = "power-saver";
    };
  };
  disabledMismatchCfg = evalPower {
    smind.power-management = {
      autoSwitch = false;
      profileOnAC = "performance";
      profileOnBattery = "power-saver";
    };
  };
  contains = needle: haystack:
    lib.hasInfix (builtins.unsafeDiscardStringContext needle) (builtins.unsafeDiscardStringContext haystack);
in
assert lib.assertMsg
  (contains ''ATTR{type}=="Mains", ACTION=="add|change", RUN+="${pkgs.systemd}/bin/systemctl restart --no-block power-profile-switch.service"'' defaultCfg.services.udev.extraRules
    && contains ''ATTR{type}=="USB", ACTION=="add|change", RUN+="${pkgs.systemd}/bin/systemctl restart --no-block power-profile-switch.service"'' defaultCfg.services.udev.extraRules
    && !(contains "SYSTEMD_WANTS" defaultCfg.services.udev.extraRules)
    && defaultCfg.systemd.services.power-profile-switch.unitConfig.StartLimitIntervalSec == 0)
  "autoSwitch=true must use systemctl restart --no-block on Mains and USB without SYSTEMD_WANTS or start-rate limit";
assert lib.assertMsg
  (!(contains "power-profile-switch" staticPowerSaverCfg.services.udev.extraRules)
    && !(staticPowerSaverCfg.systemd.services ? power-profile-switch)
    && staticPowerSaverCfg.services.power-profiles-daemon.enable
    && staticPowerSaverCfg.systemd.services.power-profile-boot.serviceConfig.ExecStart == "${pkgs.power-profiles-daemon}/bin/powerprofilesctl set power-saver")
  "autoSwitch=false with identical AC/battery profiles must omit udev/switch service and set the static profile at boot";
assert lib.assertMsg
  (!(disabledMismatchCfg.systemd.services ? power-profile-switch)
    && !(disabledMismatchCfg.systemd.services ? power-profile-boot))
  "autoSwitch=false with differing AC/battery profiles must define neither switch nor boot service";

pkgs.runCommand "power-profiles" { nativeBuildInputs = [ pkgs.bash pkgs.coreutils ]; } ''
  cat ${../pkg/charger-detect/charger-detect.sh} ${../pkg/power-profile-switch/power-profile-set.sh} > "$TMPDIR/script.sh"

  cat > "$TMPDIR/ppctl" <<EOF
  #!${pkgs.bash}/bin/bash
  printf '%s\n' "\$*" > "\$CALL_LOG"
  EOF
  chmod +x "$TMPDIR/ppctl"

  run_case() {
    local name="$1" min_watts="$2" expected="$3"
    shift 3
    export CALL_LOG="$TMPDIR/$name.log"
    rm -f "$CALL_LOG"
    "$@" &
    local bg=$!
    SETTLE_DELAY_SEC=0.05 SETTLE_CHECKS=2 SETTLE_MAX_ATTEMPTS=10 \
      bash -c 'source "$1"; main performance power-saver "$2" "$3" sleep' _ \
      "$TMPDIR/script.sh" "$TMPDIR/ppctl" "$min_watts"
    wait "$bg" || true
    local got
    got="$(cat "$CALL_LOG")"
    if [ "$got" != "$expected" ]; then
      echo "FAIL $name: expected '$expected', got '$got'"
      exit 1
    fi
    echo "PASS $name: $got"
  }

  # 1. Unplug bounce: starts at 1, flips to 0 after 25ms -> power-saver
  export POWER_SUPPLY_ROOT="$TMPDIR/ps1"
  mkdir -p "$POWER_SUPPLY_ROOT/ACAD"
  echo Mains > "$POWER_SUPPLY_ROOT/ACAD/type"
  echo 1 > "$POWER_SUPPLY_ROOT/ACAD/online"
  run_case unplug-bounce "" "set power-saver" bash -c "sleep 0.025; echo 0 > '$POWER_SUPPLY_ROOT/ACAD/online'"

  # 2. Plug bounce: starts at 0, flips to 1 after 25ms -> performance
  export POWER_SUPPLY_ROOT="$TMPDIR/ps2"
  mkdir -p "$POWER_SUPPLY_ROOT/ACAD"
  echo Mains > "$POWER_SUPPLY_ROOT/ACAD/type"
  echo 0 > "$POWER_SUPPLY_ROOT/ACAD/online"
  run_case plug-bounce "" "set performance" bash -c "sleep 0.025; echo 1 > '$POWER_SUPPLY_ROOT/ACAD/online'"

  # 3. USB-PD 65W unconstrained charger -> performance
  export PD_ROOT="$TMPDIR/pd1"
  mkdir -p "$PD_ROOT/pd0/source-capabilities/1:fixed_supply"
  echo 1 > "$PD_ROOT/pd0/source-capabilities/1:fixed_supply/unconstrained_power"
  echo 20000mV > "$PD_ROOT/pd0/source-capabilities/1:fixed_supply/voltage"
  echo 3250mA > "$PD_ROOT/pd0/source-capabilities/1:fixed_supply/maximum_current"
  run_case pd-65w-mains "60" "set performance" true

  # 4. USB-PD 100W powerbank (constrained) -> power-saver
  export PD_ROOT="$TMPDIR/pd2"
  mkdir -p "$PD_ROOT/pd0/source-capabilities/1:fixed_supply"
  echo 0 > "$PD_ROOT/pd0/source-capabilities/1:fixed_supply/unconstrained_power"
  echo 20000mV > "$PD_ROOT/pd0/source-capabilities/1:fixed_supply/voltage"
  echo 5000mA > "$PD_ROOT/pd0/source-capabilities/1:fixed_supply/maximum_current"
  run_case pd-100w-powerbank "60" "set power-saver" true

  # 5. USB-PD 45W weak mains charger -> power-saver
  export PD_ROOT="$TMPDIR/pd3"
  mkdir -p "$PD_ROOT/pd0/source-capabilities/1:fixed_supply"
  echo 1 > "$PD_ROOT/pd0/source-capabilities/1:fixed_supply/unconstrained_power"
  echo 15000mV > "$PD_ROOT/pd0/source-capabilities/1:fixed_supply/voltage"
  echo 3000mA > "$PD_ROOT/pd0/source-capabilities/1:fixed_supply/maximum_current"
  run_case pd-45w-weak "60" "set power-saver" true

  # 6. Exhausted attempts log "unsettled" and do not sleep after the final check
  export POWER_SUPPLY_ROOT="$TMPDIR/ps6"
  mkdir -p "$POWER_SUPPLY_ROOT/ACAD"
  echo Mains > "$POWER_SUPPLY_ROOT/ACAD/type"
  echo 1 > "$POWER_SUPPLY_ROOT/ACAD/online"
  export CALL_LOG="$TMPDIR/unsettled.log"
  sleep_log="$TMPDIR/sleeps.log"
  cat > "$TMPDIR/count-sleep" <<EOF
  #!${pkgs.bash}/bin/bash
  echo sleep >> "$sleep_log"
  if [ "\$(cat '$POWER_SUPPLY_ROOT/ACAD/online')" = "1" ]; then
    echo 0 > '$POWER_SUPPLY_ROOT/ACAD/online'
  else
    echo 1 > '$POWER_SUPPLY_ROOT/ACAD/online'
  fi
  EOF
  chmod +x "$TMPDIR/count-sleep"
  unsettled_out="$(SETTLE_DELAY_SEC=0 SETTLE_CHECKS=2 SETTLE_MAX_ATTEMPTS=2 \
    bash -c 'source "$1"; main performance power-saver "$2" "" "$3"' _ \
    "$TMPDIR/script.sh" "$TMPDIR/ppctl" "$TMPDIR/count-sleep")"
  echo "$unsettled_out"
  sleep_count="$(wc -l < "$sleep_log")"
  if [[ "$unsettled_out" != *"unsettled after 2 checks"* ]] || [ "$sleep_count" -ne 1 ]; then
    echo "FAIL unsettled: out='$unsettled_out' sleeps=$sleep_count"
    exit 1
  fi
  echo "PASS unsettled: logged unsettled and slept $sleep_count time"

  touch "$out"
''
