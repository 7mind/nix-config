#!/usr/bin/env bash
set -euo pipefail

shell=$1
shell_schemas=$2
classic=$3
touchpad=$4
demo=$5
probe=$6
shift 6
export DASH_ORDER="${*##*/}"
uuids=(dash-probe@local)
work=$(mktemp -d)
export HOME="$work/home" XDG_CONFIG_HOME="$work/config" XDG_CACHE_HOME="$work/cache"
export XDG_DATA_HOME="$work/data" XDG_DATA_DIRS="$work/system" XDG_RUNTIME_DIR="$work/runtime"
export XDG_CONFIG_DIRS="$work/config" XDG_SESSION_TYPE=wayland XDG_CURRENT_DESKTOP=GNOME
export DBUS_SYSTEM_BUS_ADDRESS="$DBUS_SESSION_BUS_ADDRESS" GSETTINGS_BACKEND=keyfile
export LIBGL_ALWAYS_SOFTWARE=1 NO_AT_BRIDGE=1
unset DISPLAY WAYLAND_DISPLAY
fixture="$XDG_DATA_DIRS/gnome-shell/extensions/dash-probe@local"
mkdir -m 700 -p "$HOME" "$XDG_RUNTIME_DIR" "$fixture"
ln -s "$probe" "$fixture/extension.js"
printf '%s\n' '{"uuid":"dash-probe@local","name":"Dash probe","description":"Dash runtime fixture","shell-version":["51"]}' > "$fixture/metadata.json"
if (($# == 1)); then
    set -- "$classic" "$1" "$touchpad"
    gsettings --schemadir "$classic/schemas" set org.gnome.shell.extensions.classic-app-switcher hide-windows-from-overview true
    schema=org.gnome.shell.extensions.touchpad-gesture-customization
    gsettings --schemadir "$touchpad/schemas" set "$schema" pinch-3-finger-gesture NONE
    gsettings --schemadir "$touchpad/schemas" set "$schema" pinch-4-finger-gesture CLOSE_WINDOW
else
    gsettings --schemadir "$dock/schemas" set org.gnome.shell.extensions.dash-to-dock dock-position LEFT
fi
for extension in "$@"; do
    uuids+=("${extension##*/}")
    root="$work/system${#uuids[@]}"
    mkdir -p "$root/gnome-shell/extensions"
    ln -s "$extension" "$root/gnome-shell/extensions/"
    export XDG_DATA_DIRS="$XDG_DATA_DIRS:$root"
done

enabled=$(printf "'%s'," "${uuids[@]}")
gsettings --schemadir "$shell_schemas" set org.gnome.shell enabled-extensions "[${enabled%,}]"

"$shell/bin/gnome-shell" --wayland --headless --no-x11 --virtual-monitor 1024x768 >"$work/shell.log" 2>&1 &
shell_pid=$!
trap 'kill "$shell_pid" ${demo_pid-} 2>/dev/null || true; wait 2>/dev/null || true' EXIT
for ((try=0; try<60; try++)); do
    if ! kill -0 "$shell_pid" 2>/dev/null; then
        break
    fi
    active=0
    for uuid in "${uuids[@]}"; do
        info=$(gdbus call --session --timeout 1 --dest org.gnome.Shell --object-path /org/gnome/Shell \
            --method org.gnome.Shell.Extensions.GetExtensionInfo "$uuid" 2>/dev/null) || break
        case "$info" in
            *"'state': <1.0>"*) ((++active)) ;;
            *"'state': <3.0>"*"'error': <''>"*) break ;;
            *"'state': <3.0>"*) break 2 ;;
            *) break ;;
        esac
    done
    if ((active == ${#uuids[@]})) && grep -Fq 'Dash probe: waiting for GTK window' "$work/shell.log"; then
        echo "Active: ${uuids[*]}"
        WAYLAND_DISPLAY=wayland-0 GDK_BACKEND=wayland GSK_RENDERER=cairo GTK_A11Y=none "$demo" &
        demo_pid=$!
        for ((attempt=0; attempt<100; attempt++)); do
            if grep -F 'PASS Dash probe' "$work/shell.log"; then exit 0; fi
            if grep -Fq 'FAIL Dash probe' "$work/shell.log"; then break; fi
            kill -0 "$shell_pid" && kill -0 "$demo_pid" || break
            sleep 0.2
        done
        break
    fi
    sleep 0.25
done
printf '%s\n' "${info-}" >&2
grep -F 'Dash probe' "$work/shell.log" >&2 || true
tail -80 "$work/shell.log" >&2
exit 1
