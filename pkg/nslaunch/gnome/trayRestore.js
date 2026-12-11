import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';

const ACTIVITY_REFRESH_SECONDS = 2;

export function appKey(target) {
    return `${target.profile}/${target.backend}/${target.appId}`;
}

export function appIcon(target, styleClass) {
    const gicon = target.icon.startsWith('/')
        ? new Gio.FileIcon({file: Gio.File.new_for_path(target.icon)})
        : new Gio.ThemedIcon({name: target.icon});
    return new St.Icon({gicon, style_class: styleClass});
}

export class SandboxApps {
    constructor(lifetime, query, launch, onActivity) {
        this._lifetime = lifetime;
        this._query = query;
        this._launch = launch;
        this._onActivity = onActivity;
        this._windows = new Map();
        this._icons = new Map();
        this._activating = new Set();
        this._launching = new Map();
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

    _queryWindows() {
        const pids = [...new Set([...this._windows.keys()].map(window => window.get_pid()).filter(pid => pid > 0))];
        return this._query(pids);
    }

    _pollActivity(enabled) {
        if (enabled && !this._timer) {
            this._timer = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, ACTIVITY_REFRESH_SECONDS, () => {
                this._schedule();
                return GLib.SOURCE_CONTINUE;
            });
        } else if (!enabled && this._timer) {
            GLib.Source.remove(this._timer);
            this._timer = 0;
        }
    }

    _runningApps(state) {
        const apps = new Map(state.running.map(target => [appKey(target), {target, windows: []}]));
        const byPid = new Map(state.windows.map(target => [target.pid, appKey(target)]));
        for (const window of this._windows.keys()) {
            if (!window.skip_taskbar)
                apps.get(byPid.get(window.get_pid()))?.windows.push(window);
        }
        return apps;
    }

    async _update(revision) {
        const state = await this._queryWindows().catch(() => null);
        if (this._lifetime.is_cancelled() || revision !== this._revision)
            return;
        if (!state) {
            this._pollActivity(true);
            this._onActivity(null);
            return;
        }
        const apps = this._runningApps(state);
        for (const [key, {windows}] of apps) {
            if (windows.length > 0)
                this._launching.delete(key);
        }
        this._pollActivity(this._runningMonitor === null || apps.size > 0);
        const shown = new Map([...apps].filter(([, {target, windows}]) => target.panelIcon &&
            (target.showWhileVisible || windows.length === 0 || windows.some(window => window.minimized))));
        for (const [key, {panel}] of this._icons) {
            if (!shown.has(key)) {
                panel.destroy();
                this._icons.delete(key);
            }
        }
        for (const [key, {target, windows}] of shown) {
            const item = this._icons.get(key) ?? this._addIcon(key, target);
            item.button.reactive = item.button.can_focus = windows.length > 0 || target.reopenHidden;
        }
        this._onActivity(new Map([...apps].map(([key, {target, windows}]) =>
            [key, windows.length > 0 || target.reopenHidden])));
    }

    _addIcon(key, target) {
        const name = `${target.app} · ${target.profile} (${target.backend.toUpperCase()})`;
        const panel = new PanelMenu.Button(0.0, name, true);
        const icon = appIcon(target, 'system-status-icon');
        if (/^#[0-9a-f]{6}$/i.test(target.trayColor)) {
            icon.set_style(`background-color: ${target.trayColor}; border-radius: 999px; padding: 2px;`);
            icon.set_x_align(Clutter.ActorAlign.CENTER);
            icon.set_y_align(Clutter.ActorAlign.CENTER);
        }
        const button = new St.Button({accessible_name: name, child: icon});
        panel.add_child(button);
        const item = {panel, button};
        this._icons.set(key, item);
        button.connect('clicked', () => this.activate(target, global.get_current_time(), {toggle: true, launchIfStopped: false}));
        Main.panel.addToStatusArea(`nslaunch-restore/${key}`, panel, 0, 'right');
        return item;
    }

    async activate(target, timestamp, {toggle, launchIfStopped}) {
        const key = appKey(target);
        if (this._activating.has(key))
            return;
        this._activating.add(key);
        try {
            const state = await this._queryWindows();
            if (this._lifetime.is_cancelled())
                return;
            const running = this._runningApps(state).get(key);
            if (!running) {
                if (launchIfStopped)
                    this._start(key, target);
                return;
            }
            const {windows} = running;
            if (windows.length === 0) {
                if (running.target.reopenHidden)
                    this._start(key, running.target);
                return;
            }
            const workspace = global.workspace_manager.get_active_workspace();
            const visible = global.display.sort_windows_by_stacking(
                global.display.get_tab_list(Meta.TabList.NORMAL_ALL, workspace).filter(window => !window.minimized));
            const frontmost = visible.at(-1);
            const window = visible.findLast(candidate => windows.includes(candidate)) ??
                windows.sort((left, right) => Number(left.minimized) - Number(right.minimized) ||
                    right.get_user_time() - left.get_user_time())[0];
            if (toggle && window === frontmost) {
                if (window.can_minimize())
                    window.minimize();
                return;
            }
            if (window.minimized)
                window.unminimize();
            Main.activateWindow(window, timestamp);
        } catch (_error) {
            this._notifyFailure(target);
        } finally {
            this._activating.delete(key);
            if (!this._lifetime.is_cancelled())
                this._schedule();
        }
    }

    async _start(key, target) {
        if (this._launching.has(key))
            return;
        const start = {};
        this._launching.set(key, start);
        try {
            // nslaunch can stay alive for the lifetime of the app, not just until the window opens.
            await this._launch(target);
        } catch (_error) {
            if (this._launching.get(key) === start)
                this._notifyFailure(target);
        } finally {
            if (this._launching.get(key) === start)
                this._launching.delete(key);
            if (!this._lifetime.is_cancelled())
                this._schedule();
        }
    }

    _notifyFailure(target) {
        if (!this._lifetime.is_cancelled())
            Main.notifyError(`Could not open ${target.app}`, `Sandbox: ${target.profile}`);
    }

    destroy() {
        this._runningMonitor?.cancel();
        if (this._idle)
            GLib.Source.remove(this._idle);
        this._pollActivity(false);
        global.display.disconnect(this._createSignal);
        for (const window of this._windows.keys())
            this._forget(window);
        for (const {panel} of this._icons.values())
            panel.destroy();
        this._icons.clear();
    }
}
