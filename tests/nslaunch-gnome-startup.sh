#!/usr/bin/env bash
set -euo pipefail

shell=$1
schemas=$2
extension=$3
uuid=${extension##*/}
work=$(mktemp -d)
export HOME="$work/home" XDG_CONFIG_HOME="$work/config" XDG_CACHE_HOME="$work/cache"
export XDG_DATA_HOME="$work/data" XDG_DATA_DIRS="$work/system" XDG_RUNTIME_DIR="$work/runtime"
export XDG_CONFIG_DIRS="$work/config" XDG_SESSION_TYPE=wayland XDG_CURRENT_DESKTOP=GNOME
export DBUS_SYSTEM_BUS_ADDRESS="$DBUS_SESSION_BUS_ADDRESS" GSETTINGS_BACKEND=keyfile
export LIBGL_ALWAYS_SOFTWARE=1 NO_AT_BRIDGE=1 NSLAUNCH_TEST_LOG="$work/commands.log"
unset DISPLAY WAYLAND_DISPLAY
mkdir -m 700 -p "$HOME" "$XDG_RUNTIME_DIR" "$XDG_DATA_DIRS/gnome-shell/extensions"
ln -s "$extension" "$XDG_DATA_DIRS/gnome-shell/extensions/$uuid"
gsettings --schemadir "$schemas" set org.gnome.shell enabled-extensions "['$uuid']"

"$shell/bin/gnome-shell" --wayland --headless --no-x11 --virtual-monitor 1024x768 >"$work/shell.log" 2>&1 &
shell_pid=$!
trap 'kill "$shell_pid" 2>/dev/null || true; wait "$shell_pid" 2>/dev/null || true' EXIT
for ((try=0; try<60; try++)); do
    if ! kill -0 "$shell_pid" 2>/dev/null; then
        break
    fi
    if info=$(gdbus call --session --timeout 1 --dest org.gnome.Shell --object-path /org/gnome/Shell \
        --method org.gnome.Shell.Extensions.GetExtensionInfo "$uuid" 2>/dev/null); then
        case "$info" in
            *"'state': <1.0>"*)
                if grep -Fqx 'ts work desktop status' "$NSLAUNCH_TEST_LOG" 2>/dev/null; then
                    grep -Fqx 'desktop-apps' "$NSLAUNCH_TEST_LOG"
                    gdbus call --session --timeout 2 --dest org.gnome.Shell --object-path /org/gnome/Shell \
                        --method org.gnome.Shell.Extensions.DisableExtension "$uuid" | grep -q true
                    if grep -F 'JS ERROR' "$work/shell.log" | grep -F 'nslaunch'; then
                        break
                    fi
                    echo 'Sandbox Quick Settings extension enabled, queried the backend, and disabled'
                    exit 0
                fi ;;
            *"'state': <3.0>"*"'error': <''>"*) ;;
            *"'state': <3.0>"*) break ;;
        esac
    fi
    sleep 0.25
done
printf '%s\n' "${info-}" >&2
tail -80 "$work/shell.log" >&2
exit 1
