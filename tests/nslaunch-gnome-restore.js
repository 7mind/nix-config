import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import St from 'gi://St';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const BUTTON = 'nslaunch-restore/work/ts/slack';
const NSLAUNCH_UUID = 'nslaunch@7mind.io';

function checkColor(panel) {
    const icon = panel.get_first_child().get_child();
    const theme = icon.get_theme_node();
    const color = theme.get_background_color();
    const [width, height] = icon.get_transformed_size();
    if (color.red !== 0x35 || color.green !== 0x84 || color.blue !== 0xe4 || color.alpha !== 0xff ||
        width <= 0 || Math.abs(width - height) > 1 || theme.get_border_radius(St.Corner.TOPLEFT) < width / 2)
        throw new Error('restore icon is missing its coloured circle');
}

export default class RestoreFixture extends Extension {
    enable() {
        let phase = 'waiting';
        let originalPid = null;
        let reloadDeadline = 0;
        this.source = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 100, () => {
            const windows = global.get_window_actors().map(actor => actor.meta_window).filter(Boolean);
            const matched = windows.find(window => window.get_title() === 'Sandboxed fixture');
            const ordinary = windows.find(window => window.get_title() === 'Ordinary fixture');
            const icon = Main.panel.statusArea[BUTTON];
            if (phase === 'waiting' && matched && ordinary) {
                if (icon)
                    throw new Error('nslaunch showed an icon before the window was minimized');
                originalPid = matched.get_pid();
                matched.minimize();
                ordinary.minimize();
                phase = 'minimized';
            } else if (phase === 'minimized' && icon) {
                if (!matched.minimized || !ordinary.minimized)
                    throw new Error('test windows both need to be minimized before the restore click');
                checkColor(icon);
                icon.get_first_child().emit('clicked', Clutter.BUTTON_PRIMARY);
                phase = 'restoring';
            } else if (phase === 'restoring' && matched && !matched.minimized && !icon) {
                if (!ordinary.minimized)
                    throw new Error('nslaunch restored the unmatched window');
                matched.delete(global.get_current_time());
                phase = 'closed';
            } else if (phase === 'closed' && !matched && icon) {
                icon.get_first_child().emit('clicked', Clutter.BUTTON_PRIMARY);
                phase = 'reopening';
            } else if (phase === 'reopening' && matched && !matched.minimized && !icon) {
                if (!ordinary.minimized || matched.get_pid() !== originalPid)
                    throw new Error('nslaunch did not restore the window in the original app process');
                matched.delete(global.get_current_time());
                ordinary.delete(global.get_current_time());
                phase = 'closing-again';
            } else if (phase === 'closing-again' && !matched && !ordinary && icon) {
                // GNOME disables non-lock-screen extensions while the screen is locked.
                if (!Main.extensionManager.disableExtension(NSLAUNCH_UUID))
                    throw new Error('test could not disable nslaunch');
                phase = 'disabled';
            } else if (phase === 'disabled' && !icon) {
                if (!Main.extensionManager.enableExtension(NSLAUNCH_UUID))
                    throw new Error('test could not re-enable nslaunch');
                reloadDeadline = GLib.get_monotonic_time() + 4 * GLib.USEC_PER_SEC;
                phase = 'reloaded';
            } else if (phase === 'reloaded') {
                if (!matched && !ordinary && icon) {
                    checkColor(icon);
                    Gio.Subprocess.new(['kill', '-TERM', String(originalPid)], Gio.SubprocessFlags.NONE);
                    phase = 'quitting';
                } else if (GLib.get_monotonic_time() > reloadDeadline) {
                    throw new Error('hidden app icon missing after re-enabling nslaunch');
                }
            } else if (phase === 'quitting' && !icon) {
                GLib.file_set_contents(GLib.getenv('NSLAUNCH_TEST_RESTORED'), 'restored the original process and removed its icon on quit\n');
                this.source = 0;
                return GLib.SOURCE_REMOVE;
            }
            return GLib.SOURCE_CONTINUE;
        });
    }

    disable() {
        if (this.source)
            GLib.Source.remove(this.source);
    }
}
