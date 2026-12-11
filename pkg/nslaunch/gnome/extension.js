import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import St from 'gi://St';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import * as QuickSettings from 'resource:///org/gnome/shell/ui/quickSettings.js';
import {TrayRestore} from './trayRestore.js';

const MAINT = '@nsmaint@';
const ICON = 'application-x-executable-symbolic';
const REFRESH_SECONDS = 3;
const CONFIRM_MICROSECONDS = 12 * GLib.USEC_PER_SEC;

function command(cancellable, ...args) {
    const process = Gio.Subprocess.new([MAINT, ...args],
        Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE);
    return new Promise((resolve, reject) => {
        process.communicate_utf8_async(null, cancellable, (source, result) => {
            try {
                const [, stdout] = source.communicate_utf8_finish(result);
                const reply = stdout ? JSON.parse(stdout) : null;
                if (!source.get_successful())
                    throw new Error(reply?.error ?? 'Sandbox information is unavailable');
                resolve(reply);
            } catch (error) {
                reject(error);
            }
        });
    });
}

function text(menu, label) {
    menu.addMenuItem(new PopupMenu.PopupMenuItem(label, {reactive: false, can_focus: false}));
}

function action(menu, label, callback, enabled) {
    const item = new PopupMenu.PopupBaseMenuItem({reactive: false, can_focus: false});
    const button = new St.Button({label, style_class: 'button', reactive: enabled, can_focus: enabled});
    if (enabled)
        button.connect('clicked', callback);
    item.add_child(button);
    menu.addMenuItem(item);
}

function confirmed(status, target) {
    if (!status || !target)
        return false;
    switch (target.operation) {
    case 'connect': return status.state === 'Running';
    case 'disconnect': return status.state === 'Stopped';
    case 'select-exit': return status.exit?.id === target.id;
    }
    return false;
}

export default class SandboxExtension extends Extension {
    enable() {
        this._lifetime = new Gio.Cancellable();
        const lifetime = this._lifetime;
        this._trayRestore = new TrayRestore(lifetime,
            pids => command(lifetime, 'desktop-restorable', ...pids.map(String)));
        this._fetching = false;
        this._busy = null;
        this._revision = 0;
        this._profiles = null;
        this._apps = null;
        this._observed = {};
        this._targets = new Map();
        this._messages = new Map();
        this._lastContent = null;
        this._pickerMenus = new Map();
        this._indicator = new QuickSettings.SystemIndicator();
        this._tile = new QuickSettings.QuickMenuToggle({title: 'Sandboxes', subtitle: 'Checking…', iconName: ICON});
        this._tile.menu.setHeader(ICON, 'Sandboxes', 'VPN controls apply only to the selected sandbox');
        this._section = new PopupMenu.PopupMenuSection();
        this._tile.menu.addMenuItem(this._section);
        this._tile.connect('clicked', () => this._tile.menu.open());
        this._tile.menu.connect('open-state-changed', (_menu, open) => {
            if (open)
                this._refresh();
        });
        this._indicator.quickSettingsItems.push(this._tile);
        Main.panel.statusArea.quickSettings.addExternalIndicator(this._indicator, 2);
        this._timer = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, REFRESH_SECONDS, () => {
            if (this._tile.menu.isOpen)
                this._refresh();
            return GLib.SOURCE_CONTINUE;
        });
        this._refresh();
    }

    disable() {
        GLib.Source.remove(this._timer);
        this._lifetime.cancel();
        this._lifetime = null;
        this._trayRestore.destroy();
        this._trayRestore = null;
        this._tile.destroy();
        this._indicator.destroy();
        this._tile = this._indicator = this._section = null;
    }

    async _refresh() {
        if (this._fetching || this._busy !== null)
            return;
        this._fetching = true;
        const revision = this._revision;
        const lifetime = this._lifetime;
        try {
            const [profiles, apps] = await Promise.all([
                command(lifetime, 'desktop-profiles').catch(() => null),
                command(lifetime, 'desktop-apps').catch(() => null),
            ]);
            const observed = {};
            for (const profile of profiles ?? []) {
                if (lifetime.is_cancelled())
                    return;
                if (profile.tailscale) {
                    const reply = await command(lifetime, 'ts', profile.name, 'desktop', 'status').catch(() => null);
                    observed[profile.name] = reply?.status ?? null;
                }
            }
            if (lifetime.is_cancelled() || this._busy !== null || revision !== this._revision)
                return;
            this._profiles = profiles;
            this._apps = apps;
            this._observed = observed;
            for (const [profile, target] of this._targets) {
                if (confirmed(observed[profile], target))
                    this._targets.delete(profile);
                else if (GLib.get_monotonic_time() >= target.deadline) {
                    this._targets.delete(profile);
                    this._messages.set(profile, 'Tailscale did not confirm the requested change');
                }
            }
            this._render();
        } finally {
            if (!lifetime.is_cancelled())
                this._fetching = false;
        }
    }

    async _change(profile, operation, id) {
        if (this._busy !== null)
            return;
        const lifetime = this._lifetime;
        this._busy = profile;
        ++this._revision;
        this._messages.delete(profile);
        this._targets.delete(profile);
        this._render();
        try {
            const args = ['ts', profile, 'desktop', operation];
            if (id !== null)
                args.push(id);
            const {status} = await command(lifetime, ...args);
            if (lifetime.is_cancelled())
                return;
            this._observed[profile] = status;
            const target = {operation, id, deadline: GLib.get_monotonic_time() + CONFIRM_MICROSECONDS};
            if (!confirmed(status, target))
                this._targets.set(profile, target);
        } catch (error) {
            if (!lifetime.is_cancelled()) {
                this._observed[profile] = null;
                this._messages.set(profile, error.message);
            }
        } finally {
            if (!lifetime.is_cancelled()) {
                this._busy = null;
                this._render();
                this._refresh();
            }
        }
    }

    _render() {
        const content = JSON.stringify([this._profiles, this._apps, this._observed, this._busy,
            [...this._messages], [...this._targets.keys()]]);
        if (content === this._lastContent)
            return;
        this._lastContent = content;
        const open = new Set([...this._pickerMenus].filter(([, item]) => item.menu.isOpen).map(([name]) => name));
        this._pickerMenus.clear();
        this._section.removeAll();
        this._tile.visible = this._profiles === null || this._profiles.length > 0;
        if (this._profiles === null) {
            this._tile.subtitle = 'Status unavailable';
            text(this._section, 'Could not load sandbox profiles');
            return;
        }
        const connected = Object.values(this._observed).filter(status => status?.state === 'Running').length;
        this._tile.subtitle = this._apps === null ? 'App status unavailable' :
            `${this._apps.length} running app${this._apps.length === 1 ? '' : 's'} · ${connected} Tailscale connected`;
        for (const profile of this._profiles) {
            this._section.addMenuItem(new PopupMenu.PopupSeparatorMenuItem(profile.name));
            const names = this._apps?.filter(app => app.profile === profile.name).map(app => app.app);
            text(this._section, names === undefined ? 'App status unavailable' :
                names.length ? `Running: ${[...new Set(names)].join(', ')}` : 'No apps running');
            if (profile.netbird)
                text(this._section, 'NetBird configured');
            if (profile.tailscale)
                this._renderTailscale(profile.name, open.has(profile.name));
        }
    }

    _renderTailscale(profile, expanded) {
        const status = this._observed[profile];
        const busy = this._busy === profile;
        const actionable = this._busy === null && !this._targets.has(profile);
        const state = status?.state;
        if (state === 'Running')
            text(this._section, 'Tailscale connected');
        else if (state === 'Stopped')
            text(this._section, 'Disconnected · offline');
        else if (state === 'NeedsLogin' || state === 'NeedsMachineAuth')
            text(this._section, 'Tailscale sign-in required');
        else if (state === 'Starting')
            text(this._section, 'Tailscale connecting…');
        else
            text(this._section, 'Tailscale status unavailable');
        if (busy || this._targets.has(profile))
            text(this._section, 'Waiting for Tailscale confirmation…');
        if (this._messages.has(profile))
            text(this._section, this._messages.get(profile));
        if (state === 'Stopped')
            action(this._section, 'Connect', () => this._change(profile, 'connect', null), actionable);
        if (state !== 'Running')
            return;
        action(this._section, 'Disconnect', () => this._change(profile, 'disconnect', null), actionable);
        const current = status.choices.find(peer => peer.id === status.exit?.id);
        const exit = status.exit ? (current?.label ?? 'Unknown exit') + (status.exit.online ? '' : ' (offline)') : 'Not confirmed';
        const picker = new PopupMenu.PopupSubMenuMenuItem(`Exit node · ${exit}`);
        this._pickerMenus.set(profile, picker);
        this._section.addMenuItem(picker);
        if (!status.choices.length)
            text(picker.menu, 'No exit nodes offered');
        for (const peer of status.choices) {
            const configured = [peer.address, peer.label, peer.label.split('.')[0]].includes(status.defaultExit);
            const label = peer.label + (peer.id === status.exit?.id ? ' · Current' : '') +
                (configured ? ' · Default' : '') + (peer.online ? '' : ' · Offline');
            action(picker.menu, label, () => this._change(profile, 'select-exit', peer.id),
                actionable && peer.online && peer.id !== status.exit?.id);
        }
        text(picker.menu, 'No direct-internet fallback');
        if (expanded)
            picker.menu.open(false);
    }
}
