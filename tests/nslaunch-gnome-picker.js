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

function click(button) {
    check(button?.reactive, `Unavailable button: ${button?.label}`);
    button.emit('clicked', 1);
}

function results(picker) {
    return picker._resultButtons.map(([, button]) => button);
}

function choose(picker, query, label) {
    picker._entry.set_text(query);
    click(results(picker).find(button => button.label === label));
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
        check(!commands().some(line => / desktop (countries|exits|select-exit)( |$)/.test(line)),
            'Catalogue or switch queried before opening the picker');

        Main.panel.statusArea.quickSettings.menu.open();
        this._tile.menu.open();
        picker.item.menu.open(false);
        await waitFor(() => results(picker).length === 2, 'NordVPN countries did not load');
        choose(picker, 'NL', 'Netherlands (NL)');
        await waitFor(() => commands().includes('wg travel desktop exits nl'), 'Country code did not reach backend');
        click(picker._changeCountry);
        choose(picker, 'France', 'France (FR)');
        await waitFor(() => results(picker).length === 5, 'Server results did not load and paginate');
        check(!picker._switch.reactive, 'Switch enabled before server selection');
        click(results(picker)[0]);
        check(results(picker)[0].label === 'fr1.nordvpn.test · Current' && !picker._switch.reactive,
            'Kernel endpoint did not mark and block the installed server');
        click(results(picker)[1]);
        picker._switch.grab_key_focus();
        await pause(250);
        const [, switchY] = picker._switch.get_transformed_position();
        const [, switchHeight] = picker._switch.get_transformed_size();
        const [, viewportY] = this._scroller.get_transformed_position();
        const [, viewportHeight] = this._scroller.get_transformed_size();
        check(switchY >= viewportY && switchY + switchHeight <= Math.min(global.stage.height, viewportY + viewportHeight),
            `Focusing Switch exit did not scroll it into view: ${switchY}+${switchHeight}; viewport ${viewportY}+${viewportHeight}`);
        click(picker._next);
        check(results(picker).length === 2 && results(picker)[1].label === 'fr7.nordvpn.test', 'Wrong server page');
        await pause(700);
        check(results(picker).length === 2 && results(picker)[1].label === 'fr7.nordvpn.test', 'Obsolete country response rendered');
        picker._entry.set_text('FR7');
        check(results(picker).length === 1 && results(picker)[0].label === 'fr7.nordvpn.test', 'Hostname filter failed');
        check(!commands().some(line => line.includes(' desktop select-exit')), 'Picker wrote before explicit switch');

        await waitFor(() => !this._fetching, 'Initial refresh did not finish');
        picker._entry.grab_key_focus();
        const focus = global.stage.get_key_focus();
        check(focus === picker._entry || focus === picker._entry.clutter_text, 'Filter could not take keyboard focus');
        GLib.file_set_contents(`${LOG}.state.apps`, 'new');
        await waitFor(() => view.apps.label.text === 'Running: New app', 'Polling did not update running apps');
        check(this._views.get('travel').nordvpn === picker && picker.item.menu.isOpen &&
            picker._entry.get_text() === 'FR7' && global.stage.get_key_focus() === focus,
            'Polling recreated the picker or lost its search/focus');

        click(results(picker)[0]);
        check(picker._switch.reactive, 'Switch unavailable after server selection');
        check(!commands().some(line => line.includes(' desktop select-exit')), 'Selecting a row wrote to the backend');
        click(picker._switch);
        check(picker._message.label.text.startsWith('Switching exit') && !picker._switch.reactive, 'No exclusive switch progress');
        await waitFor(() => picker._message.label.text.includes('prior peer restored'), 'Backend switch error not shown');
        check(view.peer.label.text === 'Active peer · 192.0.2.1:51820' &&
            view.handshake.label.text === 'No handshake observed', 'Failed switch replaced previous observations');
        await waitFor(() => !this._fetching, 'Refresh after switch failure did not finish');
        check(commands().filter(line => line.includes(' desktop select-exit')).length === 1, 'Failed switch retried automatically');

        GLib.file_set_contents(`${LOG}.state.retry`, 'yes');
        click(picker._switch);
        await waitFor(() => picker._message.label.text.includes('reachability verified'), 'Verified switch not reported');
        check(view.peer.label.text === 'Active peer · fr7.nordvpn.test' &&
            view.handshake.label.text.startsWith('Last handshake'), 'Verified peer hostname/handshake missing');
        check(results(picker)[0].label === 'fr7.nordvpn.test · Current' && !picker._switch.reactive,
            'Verified server was not marked current or can be switched to again');
    }
}
