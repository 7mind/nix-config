import GLib from 'gi://GLib';
import Meta from 'gi://Meta';

const APP_ID = 'io.smind.nslaunch.Manager';
const PLACEMENT_KEY = 'manager-window-placement';
const PLACEMENT_TYPE = '(siiii)';
const MONITOR_TRANSITION_MS = 2000;

function fit(area, saved, sameMonitor) {
    const width = Math.min(saved.width, area.width);
    const height = Math.min(saved.height, area.height);
    const x = sameMonitor ? Math.min(Math.max(saved.x, 0), area.width - width) : Math.floor((area.width - width) / 2);
    const y = sameMonitor ? Math.min(Math.max(saved.y, 0), area.height - height) : Math.floor((area.height - height) / 2);
    return [area.x + x, area.y + y, width, height];
}

export class ManagerPlacement {
    constructor({settings, windowManager, monitorManager, display, existingActors}) {
        this._settings = settings;
        this._windowManager = windowManager;
        this._monitorManager = monitorManager;
        this._display = display;
        this._windows = new Map();
        this._mapSignal = windowManager.connect('map', (_manager, actor) => this._watch(actor, true));
        this._enterSignal = display.connect('window-entered-monitor', (_display, monitor, window) => {
            const state = this._windows.get(window);
            if (!state || state.pendingMonitor !== monitor)
                return;
            state.pendingMonitor = -1;
            GLib.Source.remove(state.resizeSource);
            state.resizeSource = GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
                state.resizeSource = 0;
                this._restore(window, state, false);
                return GLib.SOURCE_REMOVE;
            });
        });
        for (const actor of existingActors)
            this._watch(actor, false);
    }

    _watch(actor, restore) {
        const window = actor.meta_window;
        if (!window || window.get_wm_class() !== APP_ID || window.get_transient_for() ||
            window.get_window_type() !== Meta.WindowType.NORMAL || this._windows.has(window))
            return;

        const state = {
            pendingMonitor: -1,
            resizeSource: 0,
            closeSignal: window.connect('unmanaging', () => {
                this._save(window);
                this._forget(window, state);
            }),
        };
        this._windows.set(window, state);
        if (restore)
            this._restore(window, state, true);
    }

    _restore(window, state, adjustAfterMove) {
        const [connector, x, y, width, height] = this._settings.get_value(PLACEMENT_KEY).deepUnpack();
        if (width <= 0 || height <= 0)
            return;
        const savedMonitor = connector ? this._monitorManager.get_monitor_for_connector(connector) : -1;
        const sameMonitor = savedMonitor >= 0;
        const currentMonitor = window.get_monitor();
        const monitor = sameMonitor ? savedMonitor :
            currentMonitor >= 0 ? currentMonitor : this._display.get_primary_monitor();
        if (monitor < 0)
            return;
        const area = window.get_work_area_for_monitor(monitor);
        if (area.width <= 0 || area.height <= 0)
            return;
        if (window.is_maximized())
            window.unmaximize();
        // Mutter can constrain the first resize to the window's previous monitor.
        if (adjustAfterMove && monitor !== currentMonitor) {
            state.pendingMonitor = monitor;
            state.resizeSource = GLib.timeout_add(GLib.PRIORITY_DEFAULT, MONITOR_TRANSITION_MS, () => {
                state.pendingMonitor = -1;
                state.resizeSource = 0;
                return GLib.SOURCE_REMOVE;
            });
        }
        window.move_resize_frame(false, ...fit(area, {x, y, width, height}, sameMonitor));
    }

    _save(window) {
        const monitor = window.get_monitor();
        if (monitor < 0)
            return;
        const area = window.get_work_area_for_monitor(monitor);
        const frame = window.get_frame_rect();
        const logical = this._monitorManager.get_logical_monitors().find(item => item.get_number() === monitor);
        const connector = logical?.get_monitors()[0]?.get_connector() ?? '';
        this._settings.set_value(PLACEMENT_KEY, new GLib.Variant(PLACEMENT_TYPE,
            [connector, frame.x - area.x, frame.y - area.y, frame.width, frame.height]));
    }

    _forget(window, state) {
        window.disconnect(state.closeSignal);
        if (state.resizeSource)
            GLib.Source.remove(state.resizeSource);
        this._windows.delete(window);
    }

    destroy() {
        this._windowManager.disconnect(this._mapSignal);
        this._display.disconnect(this._enterSignal);
        for (const [window, state] of this._windows)
            this._forget(window, state);
    }
}
