import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import St from 'gi://St';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {WindowPreview} from 'resource:///org/gnome/shell/ui/windowPreview.js';

async function waitFor(description, check) {
    console.log(`Dash probe: waiting for ${description}`);
    let result;
    while (!(result = check())) {
        await new Promise(resolve => GLib.timeout_add(GLib.PRIORITY_DEFAULT, 50, () => {
            resolve();
            return GLib.SOURCE_REMOVE;
        }));
    }
    return result;
}

function findMapped(actor, match) {
    if (!actor.mapped) return null;
    if (match(actor)) return actor;
    for (const child of actor.get_children()) {
        const found = findMapped(child, match);
        if (found) return found;
    }
    return null;
}

function dashClone(window) {
    const source = window.get_compositor_private();
    return findMapped(Main.overview.dash, a => a instanceof Clutter.Clone && a.source === source);
}

function thumbnail(window) {
    let button = dashClone(window);
    while (button && !(button instanceof St.Button)) button = button.get_parent();
    if (!button?.get_paint_opacity()) return null;
    const [x, y] = button.get_transformed_position();
    const [w, h] = button.get_transformed_size();
    const hit = global.stage.get_actor_at_pos(Clutter.PickMode.REACTIVE, x + w / 2, y + h / 2);
    return hit && button.contains(hit) ? button : null;
}

export default class Probe extends Extension {
    enable() {
        this.run().catch(error => console.error(`FAIL Dash probe: ${error} ${error.stack}`));
    }

    disable() {}

    async run() {
        const native = Main.overview.dash;
        await waitFor('startup', () => !Main.layoutManager._startingUp);
        Main.overview.hide();
        await waitFor('desktop', () => !Main.overview.visible);
        const window = await waitFor('GTK window', () => global.display.get_tab_list(Meta.TabList.NORMAL, null)[0]);
        const expected = GLib.getenv('DASH_ORDER').split(' ');
        const actual = Main.extensionManager._extensionOrder.filter(id => expected.includes(id));
        if (actual.join(' ') !== expected.join(' ') || (Main.overview.dash === native) !== (expected.length === 1))
            throw new Error(`Expected ${expected}, found ${Main.extensionManager._extensionOrder} (native: ${Main.overview.dash === native})`);

        const overviewShown = () => Main.overview.visible && !Main.overview.animationInProgress;
        const preview = () => findMapped(global.stage, a => a instanceof WindowPreview && a.metaWindow === window);
        Main.overview.show();
        await waitFor('ordinary preview', () => overviewShown() && preview());
        Main.overview.hide();
        await waitFor('desktop', () => !Main.overview.visible);
        if (Main.overview.dash === native) {
            const classic = Main.extensionManager.lookup('classic-app-switcher@mr-pixel-dev');
            const {hideCurrentApp, showRecentApp} = await import(`file://${classic.path}/windowManager.js`);
            const switcher = classic.stateObj._switcher;
            Main.activateWindow(window);
            await waitFor('focused GTK window', () => window.has_focus());
            hideCurrentApp(switcher);
            await waitFor('Classic hide', () => window.minimized);

            const settings = Main.extensionManager.lookup(expected[0]).stateObj._settings;
            const isolate = settings.get_boolean('isolate-minimized');
            let refreshed = false;
            const id = settings.connect_after('changed::isolate-minimized', () => { refreshed = true; });
            settings.set_boolean('isolate-minimized', !isolate);
            await waitFor('Dash refresh', () => refreshed);
            settings.disconnect(id);
            Main.overview.show();
            await waitFor('active Dash after Classic hide', () => overviewShown() && native.mapped);
            if (dashClone(window))
                throw new Error('Dash refresh exposed a thumbnail for a Classic-hidden window');
            settings.set_boolean('isolate-minimized', isolate);
            Main.overview.hide();
            await waitFor('desktop', () => !Main.overview.visible);
            if (!window.minimized)
                throw new Error('Classic-hidden window restored before showRecentApp');
            showRecentApp(switcher);
            await waitFor('Classic restore', () => !window.minimized && window.has_focus());
        }
        window.minimize();
        await waitFor('minimize', () => window.minimized);
        Main.overview.show();
        const button = await waitFor('clickable thumbnail on active Dash, no ordinary preview', () =>
            overviewShown() && !preview() && thumbnail(window));
        button.emit('clicked', 1);
        await waitFor('restore', () => !window.minimized);
        console.log(`PASS Dash probe: ${actual.join(' ')}`);
    }
}
