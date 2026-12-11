import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';

const HIDDEN_REFRESH_SECONDS = 2;

function targetKey(target) {
    return `${target.profile}/${target.backend}/${target.appId}`;
}

export class TrayRestore {
    constructor(lifetime, query, reopen) {
        this._lifetime = lifetime;
        this._query = query;
        this._reopen = reopen;
        this._windows = new Map();
        this._icons = new Map();
        this._activating = new Set();
        this._idle = 0;
        this._timer = 0;
        this._revision = 0;
        this._createSignal = global.display.connect('window-created', (_display, window) => this._watch(window));
        for (const actor of global.get_window_actors()) {
            if (actor.meta_window)
                this._watch(actor.meta_window);
        }
        this._runningMonitor = this._watchRunning();
        this._schedule();
    }

    _watchRunning() {
        try {
            const runtime = GLib.getenv('XDG_RUNTIME_DIR');
            if (!runtime?.startsWith('/'))
                throw new Error('nslaunch requires an absolute XDG_RUNTIME_DIR');
            const path = GLib.build_filenamev([runtime, 'nslaunch', 'running']);
            if (GLib.mkdir_with_parents(path, 0o700) !== 0)
                throw new Error('Could not create the nslaunch activity directory');
            const monitor = Gio.File.new_for_path(path).monitor_directory(Gio.FileMonitorFlags.NONE, null);
            monitor.connect('changed', (_monitor, file) => {
                if (file.get_basename().endsWith('.json'))
                    this._schedule();
            });
            return monitor;
        } catch (error) {
            logError(error, 'Could not watch nslaunch activity; polling instead');
            return null;
        }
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

    _pids(windows) {
        return [...new Set(windows.map(window => window.get_pid()).filter(pid => pid > 0))];
    }

    _refreshHidden(enabled) {
        if (enabled && !this._timer) {
            this._timer = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, HIDDEN_REFRESH_SECONDS, () => {
                this._schedule();
                return GLib.SOURCE_CONTINUE;
            });
        } else if (!enabled && this._timer) {
            GLib.Source.remove(this._timer);
            this._timer = 0;
        }
    }

    async _update(revision) {
        const windows = [...this._windows.keys()].sort((left, right) => right.get_user_time() - left.get_user_time());
        const state = await this._query(this._pids(windows)).catch(() => null);
        if (this._lifetime.is_cancelled() || revision !== this._revision)
            return;
        if (!state) {
            this._refreshHidden(true);
            return;
        }
        const byPid = new Map(state.windows.map(target => [target.pid, target]));
        const withWindow = new Set();
        const selected = new Map();
        for (const window of windows) {
            const target = byPid.get(window.get_pid());
            if (!target || !this._windows.has(window))
                continue;
            withWindow.add(target.instance);
            const key = targetKey(target);
            if ((target.showWhileVisible || window.minimized) && !selected.has(key))
                selected.set(key, {window, target});
        }
        for (const target of state.running) {
            const key = targetKey(target);
            if (target.reopenHidden && !withWindow.has(target.instance) && !selected.has(key))
                selected.set(key, {window: null, target});
        }
        this._refreshHidden(this._runningMonitor === null || [...selected.values()].some(entry => entry.window === null));
        for (const [key, icon] of this._icons) {
            if (!selected.has(key)) {
                icon.panel.destroy();
                this._icons.delete(key);
            }
        }
        for (const [key, entry] of selected) {
            const icon = this._icons.get(key);
            if (icon)
                Object.assign(icon, entry);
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
        const icon = new St.Icon({gicon, style_class: 'system-status-icon'});
        if (/^#[0-9a-f]{6}$/i.test(target.trayColor)) {
            icon.set_style(`background-color: ${target.trayColor}; border-radius: 999px; padding: 2px;`);
            icon.set_x_align(Clutter.ActorAlign.CENTER);
            icon.set_y_align(Clutter.ActorAlign.CENTER);
        }
        const button = new St.Button({accessible_name: name, can_focus: true, reactive: true, child: icon});
        panel.add_child(button);
        this._icons.set(key, {panel, window, target});
        button.connect('clicked', () => this._restore(key, global.get_current_time()));
        Main.panel.addToStatusArea(`nslaunch-restore/${key}`, panel, 0, 'right');
    }

    async _restore(key, timestamp) {
        const icon = this._icons.get(key);
        if (!icon || this._activating.has(key))
            return;
        const {window, target} = icon;
        this._activating.add(key);
        try {
            const pids = window ? [window.get_pid()] : this._pids([...this._windows.keys()]);
            const state = await this._query(pids);
            const current = this._icons.get(key);
            if (this._lifetime.is_cancelled() || !current || current.window !== window || current.target.instance !== target.instance)
                return;
            if (window) {
                if (!this._windows.has(window) || !state.windows.some(match => match.pid === window.get_pid() &&
                    match.instance === target.instance && (match.showWhileVisible || window.minimized)))
                    return;
                if (window.minimized)
                    window.unminimize();
                Main.activateWindow(window, timestamp);
            } else if (state.running.some(match => match.instance === target.instance && match.reopenHidden) &&
                       !state.windows.some(match => match.instance === target.instance)) {
                await this._reopen(target);
            }
        } catch (_error) {
            if (!this._lifetime.is_cancelled())
                Main.notifyError(`Could not restore ${target.app}`, `Sandbox: ${target.profile}`);
        } finally {
            this._activating.delete(key);
            if (!this._lifetime.is_cancelled())
                this._schedule();
        }
    }

    destroy() {
        this._runningMonitor?.cancel();
        if (this._idle)
            GLib.Source.remove(this._idle);
        this._refreshHidden(false);
        global.display.disconnect(this._createSignal);
        for (const window of this._windows.keys())
            this._forget(window);
        for (const icon of this._icons.values())
            icon.panel.destroy();
        this._icons.clear();
    }
}
