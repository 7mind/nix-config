import GLib from 'gi://GLib';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import SandboxExtension from './implementation.js';

const LOG = GLib.getenv('NSLAUNCH_TEST_LOG');

function check(condition, message) {
    if (!condition)
        throw new Error(message);
}

function pause(ms) {
    return new Promise(resolve => {
        GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
            resolve();
            return GLib.SOURCE_REMOVE;
        });
    });
}

async function waitFor(condition, message) {
    const deadline = GLib.get_monotonic_time() + 6 * GLib.USEC_PER_SEC;
    while (!condition()) {
        check(GLib.get_monotonic_time() < deadline, message);
        await pause(20);
    }
}

function commands() {
    const [, bytes] = GLib.file_get_contents(LOG);
    return new TextDecoder().decode(bytes).trim().split('\n');
}

export default class SandboxExtensionFixture extends SandboxExtension {
    enable() {
        super.enable();
        const lifetime = this._lifetime;
        const report = result => {
            if (!lifetime.is_cancelled())
                GLib.file_set_contents(`${LOG}.result`, result);
        };
        this._testHybridTile(lifetime).then(() => report('ok\n'), error => report(`${error.message}\n${error.stack}\n`));
    }

    async _testHybridTile(lifetime) {
        const restored = GLib.getenv('NSLAUNCH_TEST_RESTORED');
        await waitFor(() => lifetime.is_cancelled() || GLib.file_test(restored, GLib.FileTest.EXISTS),
            'Tray restore fixture did not finish');
        if (lifetime.is_cancelled())
            return;
        await waitFor(() => this._views.has('travel') && this._views.has('work'), 'Sandbox views did not load');
        check(this._newItem.visible, 'New Dynamic Sandbox menu item should be visible when dynamicEnabled is true');

        // 1. Clicking the Quick Settings tile itself launches/focuses the Manager UI
        this._tile.emit('clicked', 1);
        await waitFor(() => commands().includes('manager: open'),
            'Clicking the Sandboxes Quick Settings tile did not launch the Manager');

        // 2. Opening the chevron menu shows compact app launch/focus without inline VPN pickers
        const openMenu = () => {
            Main.panel.statusArea.quickSettings.menu.open();
            this._tile.menu.open();
        };
        const view = this._views.get('travel');
        const browser = view.appRows[0].item;
        const browserIcon = () => Main.panel.statusArea['nslaunch-restore/travel/wg/brave'];
        const browserWindow = () => global.get_window_actors().map(actor => actor.meta_window)
            .find(window => window?.get_title() === 'Launched browser fixture');
        check(!browserIcon() && browser.sensitive, 'A stopped app needs a launcher, not a panel icon');
        const stoppedLabel = browser.label.text;

        openMenu();
        browser.activate(null);
        await waitFor(() => browserIcon() && browserWindow() && browser.label.text !== stoppedLabel,
            'The compact menu launcher did not start Brave and mark it as running');
        const win = browserWindow();
        win.minimize();
        openMenu();
        browser.activate(null);
        await waitFor(() => !win.minimized && global.display.focus_window === win,
            'Activating the running app from the compact menu did not restore its window');
        check(browserWindow() === win, 'The menu replaced the running window');

        // 3. Quitting closes window and removes panel icon
        win.delete(global.get_current_time());
        await waitFor(() => !browserIcon() && browser.label.text === stoppedLabel,
            'A quitting app kept its panel icon or running marker');

        // 4. Footer action "New Dynamic Sandbox…" opens Manager with --new
        openMenu();
        this._newItem.activate(null);
        await waitFor(() => commands().includes('manager: --new'),
            'Activating New Dynamic Sandbox did not launch Manager with --new');
    }
}
