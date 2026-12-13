#!/usr/bin/env bash
set -euo pipefail

shell=$1
schemas=$2
extension=$3
work=$(mktemp -d)
export HOME="$work/home" XDG_CONFIG_HOME="$work/config" XDG_CACHE_HOME="$work/cache"
export XDG_DATA_HOME="$work/data" XDG_DATA_DIRS="$work/system" XDG_RUNTIME_DIR="$work/runtime"
export XDG_CONFIG_DIRS="$work/config" XDG_SESSION_TYPE=wayland XDG_CURRENT_DESKTOP=GNOME
export DBUS_SYSTEM_BUS_ADDRESS="$DBUS_SESSION_BUS_ADDRESS" GSETTINGS_BACKEND=keyfile
export LIBGL_ALWAYS_SOFTWARE=1 NO_AT_BRIDGE=1
export REFRESH_TRIGGER="$work/activate"
unset DISPLAY WAYLAND_DISPLAY
user_extensions="$XDG_DATA_HOME/gnome-shell/extensions"
system_extensions="$XDG_DATA_DIRS/gnome-shell/extensions"
mkdir -m 700 -p "$HOME" "$XDG_RUNTIME_DIR" "$user_extensions" "$system_extensions"

make_extension() {
    local root=$1 uuid=$2
    mkdir -p "$root/$uuid"
    printf '{"uuid":"%s","name":"%s","description":"Refresh runtime fixture","shell-version":["51"]}\n' \
        "$uuid" "$uuid" > "$root/$uuid/metadata.json"
    cp "$work/fixture.js" "$root/$uuid/extension.js"
}

cat > "$work/fixture.js" <<'EOF'
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
export default class Fixture extends Extension {
    enable() { console.log(`REFRESH_EVENT enable ${this.uuid}`); }
    disable() { console.log(`REFRESH_EVENT disable ${this.uuid}`); }
}
EOF

uuid=${extension##*/}
ln -s "$extension" "$system_extensions/$uuid"
make_extension "$system_extensions" first@refresh.test
make_extension "$system_extensions" second@refresh.test
make_extension "$system_extensions" driver@refresh.test
cat > "$system_extensions/driver@refresh.test/extension.js" <<'EOF'
import GLib from 'gi://GLib';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {PopupMenuItem} from 'resource:///org/gnome/shell/ui/popupMenu.js';
export default class Driver extends Extension {
    enable() {
        this.source = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 80, () => {
            const trigger = GLib.getenv('REFRESH_TRIGGER');
            if (!GLib.file_test(trigger, GLib.FileTest.EXISTS))
                return GLib.SOURCE_CONTINUE;
            GLib.unlink(trigger);
            const items = Main.panel.statusArea.quickSettings._system._systemItem.menu._getMenuItems();
            const index = items.findIndex(item => item.label?.text === _('Log Out…'));
            const action = items[index - 1];
            if (!(action instanceof PopupMenuItem)) {
                console.error('REFRESH_EVENT no action immediately above Log Out');
                return GLib.SOURCE_CONTINUE;
            }
            action.activate(null);
            return GLib.SOURCE_CONTINUE;
        });
    }
    disable() { GLib.Source.remove(this.source); }
}
EOF

gnome_settings() {
    gsettings --schemadir "$schemas" "$1" org.gnome.shell "$2" "${@:3}"
}
gnome_settings set allow-extension-installation true
gnome_settings set enabled-extensions "['driver@refresh.test', '$uuid', 'first@refresh.test', 'second@refresh.test', 'new-enabled@refresh.test', 'blocked@refresh.test']"
gnome_settings set disabled-extensions "['blocked@refresh.test']"
enabled_before=$(gnome_settings get enabled-extensions)
disabled_before=$(gnome_settings get disabled-extensions)

"$shell/bin/gnome-shell" --wayland --headless --no-x11 --virtual-monitor 1024x768 >"$work/shell.log" 2>&1 &
shell_pid=$!
cleanup() {
    local status=$?
    if ((status != 0)); then tail -100 "$work/shell.log" >&2; fi
    kill "$shell_pid" 2>/dev/null || true
    wait "$shell_pid" 2>/dev/null || true
    rm -r -- "$work"
}
trap cleanup EXIT

wait_until() {
    for ((attempt=0; attempt<80; attempt++)); do
        if "$@"; then return; fi
        kill -0 "$shell_pid" || break
        sleep 0.15
    done
    printf 'Timed out waiting for %s\n' "$*" >&2
    return 1
}

info() {
    gdbus call --session --timeout 1 --dest org.gnome.Shell --object-path /org/gnome/Shell \
        --method org.gnome.Shell.Extensions.GetExtensionInfo "$1" 2>/dev/null
}
state_is() {
    info "$1" | grep -Fq "'state': <$2.0>"
}

wait_until state_is driver@refresh.test 1
wait_until state_is first@refresh.test 1
wait_until state_is second@refresh.test 1
initial_order=$(grep -oE 'REFRESH_EVENT enable (first|second)@refresh.test' "$work/shell.log" | awk '{print $NF}')
[[ $(info new-enabled@refresh.test) == '(@a{sv} {},)' ]]
make_extension "$work/packages" new-enabled@refresh.test
ln -s "$work/packages/new-enabled@refresh.test" "$system_extensions/new-enabled@refresh.test"
make_extension "$user_extensions" new-disabled@refresh.test
make_extension "$user_extensions" blocked@refresh.test

# The already-configured extension activates; discovery alone enables neither of the others.
touch "$REFRESH_TRIGGER"
wait_until state_is new-enabled@refresh.test 1
wait_until state_is new-disabled@refresh.test 6
wait_until state_is blocked@refresh.test 6
state_is "$uuid" 1

# Both preexisting fixtures must stop once in reverse order, then start in the original order.
expected=$(printf '%s\n' "$initial_order" | tac | awk '{print "disable", $0}'; printf '%s\n' "$initial_order" | awk '{print "enable", $0}')
actual=$(grep -oE 'REFRESH_EVENT (enable|disable) (first|second)@refresh.test' "$work/shell.log" | tail -n +3 | cut -d ' ' -f 2-)
[[ "$actual" == "$expected" ]]
[[ $(gnome_settings get enabled-extensions) == "$enabled_before" ]]
[[ $(gnome_settings get disabled-extensions) == "$disabled_before" ]]

# Repeat with user installs disallowed. System discovery must still work.
gnome_settings set allow-extension-installation false
make_extension "$system_extensions" later-system@refresh.test
make_extension "$user_extensions" later-user@refresh.test
touch "$REFRESH_TRIGGER"
wait_until state_is later-system@refresh.test 6
[[ $(info later-user@refresh.test) == '(@a{sv} {},)' ]]
grep -Fq 'REFRESH_EVENT disable new-enabled@refresh.test' "$work/shell.log"
[[ $(grep -Fc 'REFRESH_EVENT enable new-enabled@refresh.test' "$work/shell.log") == 2 ]]
state_is new-enabled@refresh.test 1
state_is new-disabled@refresh.test 6
state_is blocked@refresh.test 6
printf 'PASS: menu placement, lifecycle order, discovery and installation policy, retained settings, and repeat refresh\n'
