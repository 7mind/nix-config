#!/usr/bin/env bash
set -euo pipefail

shell=$1
schemas=$2
extension=$3
window_client=$4
restore_fixture=$5
picker_fixture=$6
uuid=${extension##*/}
observer_uuid=nslaunch-restore-test@local
work=$(mktemp -d)
export HOME="$work/home" XDG_CONFIG_HOME="$work/config" XDG_CACHE_HOME="$work/cache"
export XDG_DATA_HOME="$work/data" XDG_DATA_DIRS="$work/system" XDG_RUNTIME_DIR="$work/runtime"
export XDG_CONFIG_DIRS="$work/config" XDG_SESSION_TYPE=wayland XDG_CURRENT_DESKTOP=GNOME
export DBUS_SYSTEM_BUS_ADDRESS="$DBUS_SESSION_BUS_ADDRESS" GSETTINGS_BACKEND=keyfile
export LIBGL_ALWAYS_SOFTWARE=1 NO_AT_BRIDGE=1 NSLAUNCH_TEST_LOG="$work/commands.log"
export NSLAUNCH_TEST_RESTORE_PID="$work/restore-pid" NSLAUNCH_TEST_RESTORED="$work/restored"
unset DISPLAY WAYLAND_DISPLAY
staged_extension="$XDG_DATA_DIRS/gnome-shell/extensions/$uuid"
mkdir -m 700 -p "$HOME" "$XDG_RUNTIME_DIR" "$staged_extension"
ln -s "$extension/metadata.json" "$extension/trayRestore.js" "$staged_extension/"
ln -s "$extension/extension.js" "$staged_extension/implementation.js"
cp "$picker_fixture" "$staged_extension/extension.js"
observer="$XDG_DATA_DIRS/gnome-shell/extensions/$observer_uuid"
mkdir -p "$observer"
printf '{"uuid":"%s","name":"Restore fixture","description":"Exercise the restore button","shell-version":["%s"]}\n' \
    "$observer_uuid" "$(jq -r '."shell-version"[0]' "$extension/metadata.json")" > "$observer/metadata.json"
cp "$restore_fixture" "$observer/extension.js"
gsettings --schemadir "$schemas" set org.gnome.shell enabled-extensions "['$uuid', '$observer_uuid']"

"$shell/bin/gnome-shell" --wayland --headless --no-x11 --virtual-monitor 1024x768 >"$work/shell.log" 2>&1 &
shell_pid=$!
clients=()
cleanup() {
    kill "$shell_pid" "${clients[@]}" 2>/dev/null || true
    wait "$shell_pid" "${clients[@]}" 2>/dev/null || true
}
trap cleanup EXIT
shopt -s nullglob
for ((try=0; try<60; try++)); do
    for display in "$XDG_RUNTIME_DIR"/wayland-*; do
        if [[ -S $display ]]; then export WAYLAND_DISPLAY=${display##*/}; break 2; fi
    done
    if ! kill -0 "$shell_pid" 2>/dev/null; then break; fi
    sleep .25
done
if [[ -z ${WAYLAND_DISPLAY:-} ]]; then tail -80 "$work/shell.log" >&2; exit 1; fi
"$window_client" --title='Sandboxed fixture' sleep infinity >"$work/matched.log" 2>&1 &
clients+=("$!")
printf '%s\n' "$!" > "$NSLAUNCH_TEST_RESTORE_PID"
"$window_client" --title='Ordinary fixture' sleep infinity >"$work/ordinary.log" 2>&1 &
clients+=("$!")
for ((try=0; try<60; try++)); do
    if ! kill -0 "$shell_pid" 2>/dev/null; then
        break
    fi
    if info=$(gdbus call --session --timeout 1 --dest org.gnome.Shell --object-path /org/gnome/Shell \
        --method org.gnome.Shell.Extensions.GetExtensionInfo "$uuid" 2>/dev/null); then
        case "$info" in
            *"'state': <1.0>"*)
                if [[ -f "$NSLAUNCH_TEST_LOG.result" ]]; then
                    tail -n 40 "$NSLAUNCH_TEST_LOG.result"
                    grep -Fqx 'ok' "$NSLAUNCH_TEST_LOG.result" || break
                    test -e "$NSLAUNCH_TEST_RESTORED"
                    grep -Fqx 'ts work desktop status' "$NSLAUNCH_TEST_LOG"
                    grep -Fqx 'desktop-apps' "$NSLAUNCH_TEST_LOG"
                    if grep -Fq 'wg manual desktop' "$NSLAUNCH_TEST_LOG"; then
                        echo 'Unexpected desktop backend call for plain WireGuard' >&2
                        break
                    fi
                    diff -u <(printf '%s\n' 'wg travel desktop select-exit fr fr7.nordvpn.test'{,}) \
                        <(grep 'desktop select-exit' "$NSLAUNCH_TEST_LOG")
                    gdbus call --session --timeout 2 --dest org.gnome.Shell --object-path /org/gnome/Shell \
                        --method org.gnome.Shell.Extensions.DisableExtension "$uuid" | grep -q true
                    if grep -F 'JS ERROR' "$work/shell.log" | grep -F 'nslaunch'; then
                        break
                    fi
                    echo 'The panel icon restored only the matched window; the NordVPN picker passed'
                    exit 0
                fi ;;
            *"'state': <3.0>"*"'error': <''>"*) ;;
            *"'state': <3.0>"*) break ;;
        esac
    fi
    sleep 0.25
done
printf '%s\n' "${info-}" >&2
tail -n 80 "$work/shell.log" "$work/matched.log" "$work/ordinary.log" >&2
if [[ -f $NSLAUNCH_TEST_LOG ]]; then
    printf '%s\n' 'nsmaint commands:' >&2
    tail -n 20 "$NSLAUNCH_TEST_LOG" >&2
fi
exit 1
