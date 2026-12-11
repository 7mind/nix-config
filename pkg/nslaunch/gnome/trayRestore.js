import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';

function targetKey(target) {
    return `${target.profile}/${target.backend}/${target.appId}`;
}

export class TrayRestore {
    constructor(lifetime, query) {
        this._lifetime = lifetime;
        this._query = query;
        this._windows = new Map();
        this._icons = new Map();
        this._idle = 0;
        this._revision = 0;
        this._createSignal = global.display.connect('window-created', (_display, window) => this._watch(window));
        for (const actor of global.get_window_actors()) {
            if (actor.meta_window)
                this._watch(actor.meta_window);
        }
        this._schedule();
    }

    _watch(window) {
        if (this._windows.has(window))
            return;
        this._windows.set(window, [
            window.connect('notify::minimized', () => this._schedule()),
            window.connect('unmanaged', () => {
                this._forget(window);
                this._schedule();
            }),
        ]);
        this._schedule();
    }

    _forget(window) {
        for (const signal of this._windows.get(window))
            window.disconnect(signal);
        this._windows.delete(window);
    }

    _schedule() {
        ++this._revision;
        if (this._idle)
            return;
        this._idle = GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
            this._idle = 0;
            this._update(this._revision);
            return GLib.SOURCE_REMOVE;
        });
    }

    async _update(revision) {
        const windows = [...this._windows.keys()]
            .filter(window => window.minimized && window.get_pid() > 0)
            .sort((left, right) => right.get_user_time() - left.get_user_time());
        const pids = [...new Set(windows.map(window => window.get_pid()))];
        const targets = pids.length ? await this._query(pids).catch(() => []) : [];
        if (this._lifetime.is_cancelled() || revision !== this._revision)
            return;
        const byPid = new Map(targets.map(target => [target.pid, target]));
        const selected = new Map();
        for (const window of windows) {
            const target = byPid.get(window.get_pid());
            if (!target || !window.minimized || !this._windows.has(window))
                continue;
            const key = targetKey(target);
            if (!selected.has(key))
                selected.set(key, {window, target});
        }
        for (const [key, icon] of this._icons) {
            if (!selected.has(key)) {
                icon.panel.destroy();
                this._icons.delete(key);
            }
        }
        for (const [key, entry] of selected) {
            const icon = this._icons.get(key);
            if (icon)
                icon.window = entry.window;
            else
                this._addIcon(key, entry.target, entry.window);
        }
    }

    _addIcon(key, target, window) {
        const name = `Show ${target.app} · ${target.profile}`;
        const gicon = target.icon.startsWith('/')
            ? new Gio.FileIcon({file: Gio.File.new_for_path(target.icon)})
            : new Gio.ThemedIcon({name: target.icon});
        const panel = new PanelMenu.Button(0.0, name, true);
        const button = new St.Button({accessible_name: name, can_focus: true, reactive: true,
            child: new St.Icon({gicon, style_class: 'system-status-icon'})});
        panel.add_child(button);
        this._icons.set(key, {panel, window});
        button.connect('clicked', () => this._restore(key, global.get_current_time()));
        Main.panel.addToStatusArea(`nslaunch-restore/${key}`, panel, 0, 'right');
    }

    async _restore(key, timestamp) {
        const icon = this._icons.get(key);
        if (!icon)
            return;
        const window = icon.window;
        const matches = await this._query([window.get_pid()]).catch(() => []);
        if (this._lifetime.is_cancelled() || this._icons.get(key)?.window !== window ||
            !this._windows.has(window) || !window.minimized || !matches.some(target => targetKey(target) === key))
            return;
        window.unminimize();
        window.activate(timestamp);
    }

    destroy() {
        if (this._idle)
            GLib.Source.remove(this._idle);
        global.display.disconnect(this._createSignal);
        for (const window of this._windows.keys())
            this._forget(window);
        for (const icon of this._icons.values())
            icon.panel.destroy();
        this._icons.clear();
    }
}
