import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import St from 'gi://St';
import {ensureActorVisibleInScrollView} from 'resource:///org/gnome/shell/misc/animationUtils.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import * as QuickSettings from 'resource:///org/gnome/shell/ui/quickSettings.js';
import {ManagerPlacement} from './managerPlacement.js';
import {appIcon, appKey, SandboxApps} from './trayRestore.js';

const MAINT = '@nsmaint@';
const LAUNCH = '@nslaunch@';
const MANAGER = '@nslaunchManager@';
const ICON = 'security-high-symbolic';
const REFRESH_SECONDS = 4;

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

function launch(cancellable, target) {
    const process = Gio.Subprocess.new([LAUNCH, target.backend, target.profile, target.appId],
        Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE);
    return new Promise((resolve, reject) => {
        process.wait_check_async(cancellable, (source, result) => {
            try {
                source.wait_check_finish(result);
                resolve();
            } catch (error) {
                reject(error);
            }
        });
    });
}

function spawnManager(...args) {
    try {
        Gio.Subprocess.new([MANAGER, ...args],
            Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE);
    } catch (error) {
        logError(error, 'Could not launch Sandboxes Manager');
        Main.notifyError('Could not open Sandbox Manager', error.message);
    }
}

function profileSubtitle(profile) {
    const backends = [];
    if (profile.tailscale)
        backends.push('Tailscale');
    if (profile.wireguard)
        backends.push(profile.nordvpn ? 'NordVPN' : 'WireGuard');
    if (profile.ssh)
        backends.push(profile.sshHost ? `SSH · ${profile.sshHost}` : 'SSH Proxy');
    if (profile.netbird)
        backends.push('NetBird');
    const source = profile.source === 'dynamic' ? ' · Dynamic' : '';
    return `${backends.join(' · ') || 'Sandbox'}${source}`;
}

function colorDot(trayColor) {
    const color = /^#[0-9a-f]{6}$/i.test(trayColor ?? '') ? trayColor : '#77767B';
    return new St.Widget({
        style: `width: 10px; height: 10px; border-radius: 999px; background-color: ${color};`,
        y_align: Clutter.ActorAlign.CENTER,
    });
}

export default class SandboxExtension extends Extension {
    enable() {
        this._lifetime = new Gio.Cancellable();
        const lifetime = this._lifetime;
        this._managerPlacement = new ManagerPlacement({
            settings: this.getSettings(),
            windowManager: global.window_manager,
            monitorManager: global.backend.get_monitor_manager(),
            display: global.display,
            existingActors: global.get_window_actors(),
        });
        this._appControls = new SandboxApps(lifetime,
            pids => command(lifetime, 'desktop-restore-state', ...pids.map(String)),
            target => launch(lifetime, target),
            apps => {
                this._apps = apps;
                this._renderApps();
            },
            {
                onManage: profile => spawnManager('--sandbox', profile),
                onStopApp: target => command(lifetime, 'stop-app', target.profile, target.backend, target.appId),
            });
        this._fetching = false;
        this._profiles = null;
        this._profilesUnavailable = false;
        this._dynamicEnabled = false;
        this._apps = null;
        this._layout = null;
        this._views = new Map();

        this._indicator = new QuickSettings.SystemIndicator();
        this._tile = new QuickSettings.QuickMenuToggle({
            title: 'Sandboxes',
            subtitle: 'Checking…',
            iconName: ICON,
            toggleMode: false,
        });
        this._tile.menu.setHeader(ICON, 'Sandboxes', 'Click tile to open manager · quick launch below');

        this._section = new PopupMenu.PopupMenuSection();
        this._scroller = new St.ScrollView({
            child: this._section.box,
            hscrollbar_policy: St.PolicyType.NEVER,
            vscrollbar_policy: St.PolicyType.AUTOMATIC,
        });
        this._scroller.set_mouse_scrolling(true);
        this._scroller.set_touch_scrolling(true);
        this._section.actor = this._scroller;
        this._scroller._delegate = this._section;
        global.stage.connectObject('notify::key-focus', () => {
            const focus = global.stage.get_key_focus();
            if (focus?.has_allocation() && this._section.box.contains(focus))
                ensureActorVisibleInScrollView(this._scroller, focus);
        }, this._scroller);
        this._tile.menu.addMenuItem(this._section);

        this._tile.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this._manageItem = new PopupMenu.PopupMenuItem('Open Sandbox Manager…');
        this._manageItem.connect('activate', () => {
            Main.panel.statusArea.quickSettings.menu.close();
            spawnManager();
        });
        this._tile.menu.addMenuItem(this._manageItem);

        this._newItem = new PopupMenu.PopupMenuItem('New Dynamic Sandbox…');
        this._newItem.visible = false;
        this._newItem.connect('activate', () => {
            Main.panel.statusArea.quickSettings.menu.close();
            spawnManager('--new');
        });
        this._tile.menu.addMenuItem(this._newItem);

        this._tile.connect('clicked', () => {
            Main.panel.statusArea.quickSettings.menu.close();
            spawnManager();
        });
        this._tile.menu.connect('open-state-changed', (_menu, open) => {
            if (open) {
                this._setViewport();
                this._refresh();
            }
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
        this._appControls.destroy();
        this._appControls = null;
        this._managerPlacement.destroy();
        this._managerPlacement = null;
        this._tile.destroy();
        this._indicator.destroy();
        this._tile = this._indicator = this._section = this._scroller = null;
        this._manageItem = this._newItem = null;
    }

    async _refresh() {
        if (this._fetching)
            return;
        this._fetching = true;
        const lifetime = this._lifetime;
        try {
            const [profiles, catalog] = await Promise.all([
                command(lifetime, 'desktop-profiles').catch(() => null),
                command(lifetime, 'catalog').catch(() => null),
            ]);
            if (lifetime.is_cancelled())
                return;
            this._profiles = profiles ?? this._profiles;
            this._profilesUnavailable = profiles === null;
            this._dynamicEnabled = Boolean(catalog?.dynamicEnabled);
            this._render();
        } finally {
            if (!lifetime.is_cancelled())
                this._fetching = false;
        }
    }

    _setViewport() {
        const workArea = Main.layoutManager.getWorkAreaForMonitor(Main.layoutManager.primaryIndex);
        const scale = St.ThemeContext.get_for_stage(global.stage).scale_factor;
        this._scroller.style = `max-height: ${Math.floor(workArea.height * 0.37 / scale)}px;`;
    }

    _buildLayout() {
        this._setViewport();
        this._views.clear();
        this._section.removeAll();
        for (const profile of this._profiles ?? []) {
            const {name} = profile;
            const header = new PopupMenu.PopupBaseMenuItem({reactive: false, can_focus: false});
            const rowBox = new St.BoxLayout({
                orientation: Clutter.Orientation.HORIZONTAL,
                x_expand: true,
                style: 'spacing: 8px;',
            });
            rowBox.add_child(colorDot(profile.trayColor));
            rowBox.add_child(new St.Label({text: name, style: 'font-weight: bold;', y_align: Clutter.ActorAlign.CENTER}));
            rowBox.add_child(new St.Label({
                text: profileSubtitle(profile),
                style: 'font-size: 0.85em; opacity: 0.72;',
                y_align: Clutter.ActorAlign.CENTER,
            }));
            header.add_child(rowBox);
            this._section.addMenuItem(header);

            const backends = new Set((profile.apps ?? []).map(target => target.backend));
            const appRows = (profile.apps ?? []).map(target => {
                const label = backends.size > 1 ? `${target.app} (${target.backend.toUpperCase()})` : target.app;
                const item = new PopupMenu.PopupMenuItem(label);
                item.insert_child_at_index(appIcon(target, 'popup-menu-icon'), 0);
                item.connect('activate', () => {
                    const timestamp = global.get_current_time();
                    Main.panel.statusArea.quickSettings.menu.close();
                    this._appControls.activate(target, timestamp, {toggle: false, launchIfStopped: true});
                });
                this._section.addMenuItem(item);
                return {item, label, key: appKey(target)};
            });
            this._views.set(name, {header, appRows});
        }
        if (this._profiles === null) {
            const msg = new PopupMenu.PopupMenuItem('Could not load sandbox profiles', {reactive: false, can_focus: false});
            this._section.addMenuItem(msg);
        } else if (this._profiles.length === 0) {
            const msg = new PopupMenu.PopupMenuItem('No sandboxes configured yet', {reactive: false, can_focus: false});
            this._section.addMenuItem(msg);
        }
    }

    _render() {
        const layout = JSON.stringify(this._profiles);
        if (layout !== this._layout) {
            this._layout = layout;
            this._buildLayout();
        }
        this._tile.visible = this._profiles === null || this._profiles.length > 0 || this._dynamicEnabled;
        this._newItem.visible = this._dynamicEnabled;
        this._renderApps();
    }

    _renderApps() {
        const count = this._profiles?.length ?? 0;
        const sandboxLabel = `${count} sandbox${count === 1 ? '' : 'es'}`;
        this._tile.subtitle = this._profilesUnavailable
            ? 'Status unavailable'
            : this._apps === null
                ? sandboxLabel
                : this._apps.size === 0
                    ? sandboxLabel
                    : `${this._apps.size} running · ${sandboxLabel}`;
        for (const {appRows} of this._views.values()) {
            for (const {item, label, key} of appRows) {
                const running = this._apps?.has(key);
                item.label.text = running ? `${label} · Running` : label;
                item.setSensitive(!this._profilesUnavailable && this._apps !== null && (!running || this._apps.get(key)));
            }
        }
    }
}
