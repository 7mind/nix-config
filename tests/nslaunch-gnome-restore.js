import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const BUTTON = 'nslaunch-restore/work/ts/slack';

export default class RestoreFixture extends Extension {
    enable() {
        let phase = 'waiting';
        this.source = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 100, () => {
            const windows = global.get_window_actors().map(actor => actor.meta_window).filter(Boolean);
            const matched = windows.find(window => window.get_title() === 'Sandboxed fixture');
            const ordinary = windows.find(window => window.get_title() === 'Ordinary fixture');
            const icon = Main.panel.statusArea[BUTTON];
            if (!matched || !ordinary)
                return GLib.SOURCE_CONTINUE;
            if (phase === 'waiting') {
                if (icon)
                    throw new Error('nslaunch showed an icon before the window was minimized');
                matched.minimize();
                ordinary.minimize();
                phase = 'minimized';
            } else if (phase === 'minimized' && icon) {
                if (!matched.minimized || !ordinary.minimized)
                    throw new Error('test windows both need to be minimized before the restore click');
                icon.get_first_child().emit('clicked', Clutter.BUTTON_PRIMARY);
                phase = 'restoring';
            } else if (phase === 'restoring' && !matched.minimized && !icon) {
                if (!ordinary.minimized)
                    throw new Error('nslaunch restored the unmatched window');
                GLib.file_set_contents(GLib.getenv('NSLAUNCH_TEST_RESTORED'), 'matched window only\n');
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
