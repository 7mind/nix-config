import GLib from 'gi://GLib';
import St from 'gi://St';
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

function click(button) {
    check(button?.reactive, `Unavailable button: ${button?.label}`);
    button.emit('clicked', 1);
}

function results(picker) {
    return picker._resultButtons.map(([, button]) => button);
}

function choose(picker, query, name) {
    picker._entry.set_text(query);
    const buttons = results(picker);
    check(buttons.length === 1 && buttons[0].accessible_name === name,
        `Filtering by ${query} did not find ${name}`);
    click(buttons[0]);
}

export default class SandboxExtensionFixture extends SandboxExtension {
    enable() {
        super.enable();
        const lifetime = this._lifetime;
        const report = result => {
            if (!lifetime.is_cancelled())
                GLib.file_set_contents(`${LOG}.result`, result);
        };
        this._testPicker(lifetime).then(() => report('ok\n'), error => report(`${error.message}\n${error.stack}\n`));
    }

    async _testPicker(lifetime) {
        const restored = GLib.getenv('NSLAUNCH_TEST_RESTORED');
        await waitFor(() => lifetime.is_cancelled() || GLib.file_test(restored, GLib.FileTest.EXISTS),
            'Tray restore fixture did not finish');
        if (lifetime.is_cancelled())
            return;
        await waitFor(() => this._views.has('travel'), 'VPN views did not load');
        const view = this._views.get('travel');
        const picker = view.nordvpn;
        const manual = this._views.get('manual');
        check(!manual.nordvpn && !this._views.get('work').nordvpn, 'Non-NordVPN profile offers NordVPN picker');
        check(!manual.peer && this._section.box.get_children().some(actor => actor.label?.text === 'WireGuard configured'),
            'Plain WireGuard profile must display configuration, not query unsupported status');
        check(view.peer.label.text === 'Active peer · 192.0.2.1:51820', 'Configured peer endpoint missing');
        check(view.handshake.label.text === 'No handshake observed', 'Missing handshake not distinguished');
        check(!commands().some(line => / desktop (countries|select-working-exit)( |$)/.test(line)),
            'Catalogue or search queried before opening the picker');

        const open = () => {
            Main.panel.statusArea.quickSettings.menu.open();
            this._tile.menu.open();
        };
        const browser = view.appRows[0].item;
        const browserIcon = () => Main.panel.statusArea['nslaunch-restore/travel/wg/brave'];
        const browserWindow = () => global.get_window_actors().map(actor => actor.meta_window)
            .find(window => window?.get_title() === 'Launched browser fixture');
        check(!browserIcon() && browser.sensitive, 'A stopped app needs a launcher, not a panel icon');
        const stoppedLabel = browser.label.text;
        open();
        browser.activate(null);
        await waitFor(() => browserIcon() && browserWindow() && browser.label.text !== stoppedLabel,
            'The menu launcher did not start Brave and mark it as running');
        const window = browserWindow();
        window.minimize();
        open();
        browser.activate(null);
        await waitFor(() => !window.minimized && global.display.focus_window === window,
            'Activating the running app from the menu did not restore its window');
        check(browserWindow() === window, 'The menu replaced the running window');

        open();
        picker.item.menu.open(false);
        await waitFor(() => results(picker).length === 7, 'Catalogue did not show all countries without paging');
        const france = results(picker).find(button => button.accessible_name === 'France');
        check(france?.label.startsWith('🇫🇷') && france.get_parent() === results(picker)[0].get_parent(),
            'The catalogue did not lay out the right flag alongside other countries');
        check(!picker._switch.reactive, 'Picker requires a selected country before finding a working exit');
        choose(picker, 'NL', 'Netherlands');
        choose(picker, 'ance', 'France');
        check(picker._selectionLabel.label.text === 'Selected · France' && picker._switch.reactive,
            'Country selection did not enable the search');
        check(!commands().some(line => / desktop (exits|select-exit|select-working-exit)( |$)/.test(line)),
            'Selecting a country queried servers or changed an exit before confirmation');

        await waitFor(() => !this._fetching, 'Initial refresh did not finish');
        picker._entry.grab_key_focus();
        const focus = global.stage.get_key_focus();
        check(focus === picker._entry || focus === picker._entry.clutter_text, 'Filter could not take keyboard focus');
        window.delete(global.get_current_time());
        await waitFor(() => !browserIcon() && browser.label.text === stoppedLabel,
            'A quitting app kept its panel icon or running marker');
        check(this._views.get('travel').nordvpn === picker && picker.item.menu.isOpen &&
            picker._entry.get_text() === 'ance' && global.stage.get_key_focus() === focus,
            'An app status update recreated the picker or lost its search/focus');

        click(picker._switch);
        check(picker._message.label.text.includes('in France') && !picker._switch.reactive && !results(picker)[0].reactive,
            'Search did not report progress or prevent a concurrent country selection');
        await waitFor(() => picker._message.label.text.includes('selection unchanged'), 'Backend exhaustion was not shown');
        check(view.peer.label.text === 'Active peer · 192.0.2.1:51820' &&
            view.handshake.label.text === 'No handshake observed', 'Failed search replaced previous observations');
        await waitFor(() => !this._fetching, 'Refresh after failure did not finish');
        check(commands().filter(line => line.includes(' desktop select-working-exit')).length === 1,
            'Failed search retried automatically');

        GLib.file_set_contents(`${LOG}.state.retry`, 'yes');
        click(picker._switch);
        await waitFor(() => picker._message.label.text.includes('selected after WireGuard, HTTPS and DNS checks'),
            'Search result was not shown');
        check(view.peer.label.text === 'Active peer · fr7.nordvpn.test' &&
            view.handshake.label.text.startsWith('Last handshake'), 'Verified peer hostname/handshake missing');

        const work = this._views.get('work');
        const buttons = () => work.tailscale.box.get_children().flatMap(row => row.get_children())
            .filter(actor => actor instanceof St.Button);
        const reconnect = () => buttons().find(button => button.label === 'Reconnect');
        check(!buttons().some(button => button.label === 'Disconnect'), 'Deprecated Disconnect button is still visible');
        click(reconnect());
        check(!reconnect().reactive, 'Reconnect enabled while cycling the connection');
        await waitFor(() => commands().includes('ts work desktop reconnect') && reconnect()?.reactive,
            'Reconnect did not finish');
        check(work.tailscalePicker.label.text.includes('office.test'), 'Reconnect lost the observed Tailscale exit');
    }
}
