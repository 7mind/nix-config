import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import Meta from 'gi://Meta';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';

const TrayAppButton = GObject.registerClass(
class TrayAppButton extends PanelMenu.Button {
    vfunc_event(_event) {
        return Clutter.EVENT_PROPAGATE;
    }
});

const ACTIVITY_REFRESH_SECONDS = 2;
const START_HIDDEN_GRACE_US = 8 * GLib.USEC_PER_SEC;
const MAX_ATTENTION_RESUPPRESS = 8;
const BACKEND_NAMES = {ts: 'Tailscale', wg: 'WireGuard', nb: 'NetBird', ssh: 'SSH Proxy'};

export function appKey(target) {
    return `${target.profile}/${target.backend}/${target.appId}`;
}

export function appIcon(target, styleClass) {
    const gicon = target.icon.startsWith('/')
        ? new Gio.FileIcon({file: Gio.File.new_for_path(target.icon)})
        : new Gio.ThemedIcon({name: target.icon});
    return new St.Icon({gicon, style_class: styleClass});
}

function applyTrayColor(icon, trayColor) {
    if (/^#[0-9a-f]{6}$/i.test(trayColor ?? '')) {
        icon.set_style(`background-color: ${trayColor}; border-radius: 999px; padding: 2px;`);
        icon.set_x_align(Clutter.ActorAlign.CENTER);
        icon.set_y_align(Clutter.ActorAlign.CENTER);
    } else {
        icon.set_style('');
    }
}

export class SandboxApps {
    constructor(lifetime, query, launch, onActivity, options = {}) {
        this._lifetime = lifetime;
        this._query = query;
        this._launch = launch;
        this._onActivity = onActivity;
        this._onManage = options.onManage ?? null;
        this._onStopApp = options.onStopApp ?? null;
        this._windows = new Map();
        this._icons = new Map();
        this._activating = new Set();
        this._launching = new Map();
        this._revealedInstances = new Set();
        this._startHiddenFirstWindow = new Map();
        this._hiddenWindows = new WeakMap();
        this._suppressedAttention = new WeakSet();
        this._revealChecks = new Set();
        this._idle = 0;
        this._timer = 0;
        this._revision = 0;
        this._createSignal = global.display.connect('window-created', (_display, window) => this._watch(window));
        // Run after extensions like steal-my-focus-window that unminimize on window-demands-attention.
        this._attentionSignal = global.display.connect_after('window-demands-attention',
            (_display, window) => this._onDemandsAttention(window));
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

    _onDemandsAttention(window) {
        const info = this._hiddenWindows.get(window);
        if (!info || this._revealedInstances.has(info.instance) || info.suppressCount >= MAX_ATTENTION_RESUPPRESS)
            return;
        const started = this._startHiddenFirstWindow.get(info.instance);
        if (started !== undefined && GLib.get_monotonic_time() - started > START_HIDDEN_GRACE_US) {
            this._revealedInstances.add(info.instance);
            return;
        }
        if (!window.minimized && window.can_minimize()) {
            ++info.suppressCount;
            this._suppressedAttention.add(window);
            window.minimize();
        }
    }

    _watch(window) {
        if (this._windows.has(window))
            return;
        this._windows.set(window, [
            window.connect('notify::minimized', () => {
                if (!window.minimized && this._hiddenWindows.has(window)) {
                    const id = GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
                        this._revealChecks.delete(id);
                        const info = this._hiddenWindows.get(window);
                        if (this._suppressedAttention.has(window))
                            this._suppressedAttention.delete(window);
                        else if (info && !window.minimized)
                            this._revealedInstances.add(info.instance);
                        return GLib.SOURCE_REMOVE;
                    });
                    this._revealChecks.add(id);
                }
                this._schedule();
            }),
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
        const activeInstances = new Set(state.running.map(target => target.instance).filter(Boolean));
        for (const instance of [...this._revealedInstances]) {
            if (!activeInstances.has(instance))
                this._revealedInstances.delete(instance);
        }
        for (const instance of [...this._startHiddenFirstWindow.keys()]) {
            if (!activeInstances.has(instance))
                this._startHiddenFirstWindow.delete(instance);
        }
        const now = GLib.get_monotonic_time();
        for (const [key, {target, windows}] of apps) {
            if (windows.length > 0)
                this._launching.delete(key);
            if (!target.startHidden || !target.instance ||
                this._revealedInstances.has(target.instance) || windows.length === 0)
                continue;
            let firstAt = this._startHiddenFirstWindow.get(target.instance);
            if (firstAt !== undefined && now - firstAt > START_HIDDEN_GRACE_US) {
                this._revealedInstances.add(target.instance);
                continue;
            }
            for (const window of windows) {
                if (this._hiddenWindows.has(window))
                    continue;
                if (window.minimized || window.can_minimize()) {
                    this._hiddenWindows.set(window, {instance: target.instance, suppressCount: 0});
                    if (firstAt === undefined) {
                        firstAt = now;
                        this._startHiddenFirstWindow.set(target.instance, firstAt);
                    }
                    if (!window.minimized)
                        window.minimize();
                }
            }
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
            item.target = target;
            item.windows = windows;
            if (item.trayColor !== target.trayColor) {
                item.trayColor = target.trayColor;
                applyTrayColor(item.icon, target.trayColor);
            }
            item.button.reactive = item.button.can_focus = true;
            item.canToggle = windows.length > 0 || target.reopenHidden;
            if (item.panel.menu?.isOpen)
                this._syncMenuItems(item);
        }
        this._onActivity(new Map([...apps].map(([key, {target, windows}]) =>
            [key, windows.length > 0 || target.reopenHidden])));
    }

    _addIcon(key, target) {
        const name = `${target.app} · ${target.profile} (${target.backend.toUpperCase()})`;
        const panel = new TrayAppButton(0.0, name, false);
        const icon = appIcon(target, 'system-status-icon');
        applyTrayColor(icon, target.trayColor);
        const button = new St.Button({
            accessible_name: name,
            child: icon,
            button_mask: St.ButtonMask.PRIMARY | St.ButtonMask.SECONDARY,
        });
        panel.add_child(button);

        const item = {
            panel,
            button,
            icon,
            target,
            windows: [],
            trayColor: target.trayColor,
            canToggle: true,
        };
        this._buildIconMenu(item);
        this._icons.set(key, item);

        button.connect('clicked', (_btn, clickedButton) => {
            if (clickedButton === Clutter.BUTTON_SECONDARY) {
                this._syncMenuItems(item);
                panel.menu.toggle();
                return;
            }
            if (panel.menu.isOpen)
                panel.menu.close();
            if (item.canToggle)
                this.activate(item.target, global.get_current_time(), {toggle: true, launchIfStopped: false});
        });
        button.connect('key-press-event', (_actor, event) => {
            const sym = event.get_key_symbol();
            if (sym === Clutter.KEY_Menu ||
                (sym === Clutter.KEY_F10 && (event.get_state() & Clutter.ModifierType.SHIFT_MASK))) {
                this._syncMenuItems(item);
                panel.menu.toggle();
                return Clutter.EVENT_STOP;
            }
            return Clutter.EVENT_PROPAGATE;
        });

        Main.panel.addToStatusArea(`nslaunch-restore/${key}`, panel, 0, 'right');
        return item;
    }

    _buildIconMenu(item) {
        const menu = item.panel.menu;
        const header = new PopupMenu.PopupBaseMenuItem({reactive: false, can_focus: false});
        const headerBox = new St.BoxLayout({
            orientation: Clutter.Orientation.HORIZONTAL,
            x_expand: true,
            style: 'spacing: 10px;',
        });
        const headerIcon = appIcon(item.target, 'popup-menu-icon');
        applyTrayColor(headerIcon, item.target.trayColor);
        const textBox = new St.BoxLayout({
            orientation: Clutter.Orientation.VERTICAL,
            x_expand: true,
            style: 'spacing: 2px;',
        });
        const titleLabel = new St.Label({text: item.target.app, style: 'font-weight: bold;'});
        const subLabel = new St.Label({text: '', style: 'font-size: 0.85em; opacity: 0.78;'});
        textBox.add_child(titleLabel);
        textBox.add_child(subLabel);
        headerBox.add_child(headerIcon);
        headerBox.add_child(textBox);
        header.add_child(headerBox);
        menu.addMenuItem(header);

        menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        const showItem = new PopupMenu.PopupMenuItem('Show');
        showItem.connect('activate', () => {
            this.activate(item.target, global.get_current_time(), {toggle: false, launchIfStopped: false});
        });
        menu.addMenuItem(showItem);

        const hideItem = new PopupMenu.PopupMenuItem('Hide');
        hideItem.connect('activate', () => {
            this.hide(item.target);
        });
        menu.addMenuItem(hideItem);

        menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        let manageItem = null;
        if (this._onManage) {
            manageItem = new PopupMenu.PopupMenuItem(`Manage "${item.target.profile}"…`);
            manageItem.connect('activate', () => {
                this._onManage(item.target.profile);
            });
            menu.addMenuItem(manageItem);
        }

        const quitItem = new PopupMenu.PopupMenuItem(`Quit ${item.target.app}`);
        quitItem.connect('activate', () => {
            this.quit(item.target);
        });
        menu.addMenuItem(quitItem);

        item.menuParts = {headerIcon, titleLabel, subLabel, showItem, hideItem, manageItem, quitItem};
        this._syncMenuItems(item);
    }

    _syncMenuItems(item) {
        const {target, windows, menuParts} = item;
        if (!menuParts)
            return;
        const backendLabel = BACKEND_NAMES[target.backend] ?? target.backend.toUpperCase();
        const sourceTag = target.source === 'dynamic' ? ' · Dynamic' : '';
        menuParts.titleLabel.text = target.app;
        menuParts.subLabel.text = `${target.profile} · ${backendLabel}${sourceTag}`;
        applyTrayColor(menuParts.headerIcon, target.trayColor);

        const hasWindows = windows.length > 0;
        const hasVisibleWindow = windows.some(w => !w.minimized && w.can_minimize());
        menuParts.showItem.label.text = !hasWindows && target.reopenHidden ? 'Reopen' : 'Show';
        menuParts.showItem.setSensitive(hasWindows || Boolean(target.reopenHidden));
        menuParts.hideItem.setSensitive(hasVisibleWindow);
        if (menuParts.manageItem)
            menuParts.manageItem.label.text = `Manage "${target.profile}"…`;
        menuParts.quitItem.label.text = `Quit ${target.app}`;
    }

    async hide(target) {
        const key = appKey(target);
        try {
            const state = await this._queryWindows();
            if (this._lifetime.is_cancelled())
                return;
            const running = this._runningApps(state).get(key);
            if (!running)
                return;
            for (const window of running.windows) {
                if (!window.minimized && window.can_minimize())
                    window.minimize();
            }
        } catch (_error) {
            this._notifyFailure(target);
        } finally {
            if (!this._lifetime.is_cancelled())
                this._schedule();
        }
    }

    async quit(target) {
        const key = appKey(target);
        const timestamp = global.get_current_time();
        try {
            const state = await this._queryWindows();
            if (this._lifetime.is_cancelled())
                return;
            const running = this._runningApps(state).get(key);
            if (running && running.windows.length > 0) {
                for (const window of running.windows)
                    window.delete(timestamp);
            } else if (this._onStopApp) {
                await this._onStopApp(target);
            }
        } catch (_error) {
            this._notifyFailure(target);
        } finally {
            if (!this._lifetime.is_cancelled())
                this._schedule();
        }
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
            if (running.target.instance)
                this._revealedInstances.add(running.target.instance);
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
        for (const id of this._revealChecks)
            GLib.Source.remove(id);
        this._revealChecks.clear();
        this._pollActivity(false);
        global.display.disconnect(this._createSignal);
        global.display.disconnect(this._attentionSignal);
        for (const window of this._windows.keys())
            this._forget(window);
        for (const {panel} of this._icons.values())
            panel.destroy();
        this._icons.clear();
    }
}
