# Select a power-profiles-daemon profile based on the connected charger.
# Charger detection lives in charger-detect.sh (prepended by default.nix).
#
# Arguments:
#   $1 = profileOnAC       profile when on a qualifying charger
#   $2 = profileOnBattery  profile otherwise
#   $3 = powerprofilesctl  path to powerprofilesctl
#   $4 = minWatts          if non-empty, enable the USB-PD unconstrained-charger
#                          + wattage-floor policy; if empty, use the legacy
#                          "any Mains adapter online -> AC" behavior.
#   $5 = sleep             path to sleep binary (defaults to "sleep")

set -uo pipefail

SETTLE_DELAY_SEC="${SETTLE_DELAY_SEC:-0.3}"
SETTLE_CHECKS="${SETTLE_CHECKS:-2}"
SETTLE_MAX_ATTEMPTS="${SETTLE_MAX_ATTEMPTS:-10}"

log() { echo "power-profile-switch: $*"; }

# Sets RESOLVED_TARGET and RESOLVED_REASON in a single sysfs pass.
resolve_state() {
  local profile_ac="$1"
  local profile_battery="$2"
  local min_watts="$3"

  if [ -z "$min_watts" ]; then
    if charger_mains_online; then
      RESOLVED_TARGET="$profile_ac"
      RESOLVED_REASON="legacy: mains_online=yes"
    else
      RESOLVED_TARGET="$profile_battery"
      RESOLVED_REASON="legacy: mains_online=no"
    fi
  else
    local w
    w="$(charger_best_unconstrained_watts)"
    if [ "$w" -ge "$min_watts" ]; then
      RESOLVED_TARGET="$profile_ac"
    else
      RESOLVED_TARGET="$profile_battery"
    fi
    RESOLVED_REASON="pd-policy: best unconstrained charger=${w}W (floor ${min_watts}W)"
  fi
}

main() {
  local PROFILE_AC="${1:-performance}"
  local PROFILE_BATTERY="${2:-power-saver}"
  local PPCTL="${3:-powerprofilesctl}"
  local MIN_WATTS="${4:-}"
  local SLEEP_BIN="${5:-sleep}"

  local prev_target=""
  local stable=0
  local attempt=0
  local settled=0
  local RESOLVED_TARGET=""
  local RESOLVED_REASON=""

  while [ "$attempt" -lt "$SETTLE_MAX_ATTEMPTS" ]; do
    attempt=$((attempt + 1))
    resolve_state "$PROFILE_AC" "$PROFILE_BATTERY" "$MIN_WATTS"
    if [ "$RESOLVED_TARGET" = "$prev_target" ]; then
      stable=$((stable + 1))
    else
      prev_target="$RESOLVED_TARGET"
      stable=1
    fi
    if [ "$stable" -ge "$SETTLE_CHECKS" ]; then
      settled=1
      break
    fi
    if [ "$attempt" -lt "$SETTLE_MAX_ATTEMPTS" ]; then
      "$SLEEP_BIN" "$SETTLE_DELAY_SEC"
    fi
  done

  if [ "$settled" -eq 1 ]; then
    log "${RESOLVED_REASON} -> ${RESOLVED_TARGET} (settled after ${attempt} checks)"
  else
    log "${RESOLVED_REASON} -> ${RESOLVED_TARGET} (unsettled after ${attempt} checks)"
  fi
  "$PPCTL" set "$RESOLVED_TARGET"
}
