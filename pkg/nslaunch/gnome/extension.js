import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Pango from 'gi://Pango';
import St from 'gi://St';
import {ensureActorVisibleInScrollView} from 'resource:///org/gnome/shell/misc/animationUtils.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import * as QuickSettings from 'resource:///org/gnome/shell/ui/quickSettings.js';
import {appIcon, appKey, SandboxApps} from './trayRestore.js';

const MAINT = '@nsmaint@';
const LAUNCH = '@nslaunch@';
const ICON = 'application-x-executable-symbolic';
const REFRESH_SECONDS = 3;
const CONFIRM_MICROSECONDS = 12 * GLib.USEC_PER_SEC;
const FLAG_COLUMNS = 5;
const REGIONAL_INDICATOR_A = 0x1f1e6;

function flagLabel(code) {
    const upper = code.toUpperCase();
    if (!/^[A-Z]{2}$/.test(upper))
        return upper;
    const flag = String.fromCodePoint(...[...upper].map(letter =>
        REGIONAL_INDICATOR_A + letter.codePointAt(0) - 'A'.codePointAt(0)));
    return `${flag} ${upper}`;
}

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

function text(menu, label, wrap = false) {
    const item = new PopupMenu.PopupMenuItem(label, {reactive: false, can_focus: false});
    if (wrap) {
        item.label.clutter_text.ellipsize = Pango.EllipsizeMode.NONE;
        item.label.clutter_text.line_wrap = true;
        item.label.clutter_text.line_wrap_mode = Pango.WrapMode.WORD_CHAR;
    }
    menu.addMenuItem(item);
    return item;
}

function row(menu) {
    const item = new PopupMenu.PopupBaseMenuItem({reactive: false, can_focus: false});
    menu.addMenuItem(item);
    return item;
}

function setEnabled(button, enabled) {
    button.reactive = enabled;
    button.can_focus = enabled;
}

function buttonIn(item, label, callback, enabled = true) {
    const button = new St.Button({label, style_class: 'button', reactive: enabled, can_focus: enabled});
    button.connect('clicked', () => {
        if (button.reactive)
            callback();
    });
    item.add_child(button);
    return button;
}

function action(menu, label, callback, enabled) {
    return buttonIn(row(menu), label, callback, enabled);
}

function confirmed(status, target) {
    if (!status || !target)
        return false;
    switch (target.operation) {
    case 'connect':
    case 'reconnect': return status.state === 'Running';
    case 'select-exit': return status.exit?.id === target.id;
    }
    return false;
}

class NordVpnPicker {
    constructor(menu, loadCountries, findExit) {
        this._loadCountries = loadCountries;
        this._findExit = findExit;
        this._countries = null;
        this._country = null;
        this._load = null;
        this._loadError = null;
        this._busy = false;
        this._canSwitch = true;
        this._destroyed = false;

        this.item = new PopupMenu.PopupSubMenuMenuItem('Choose NordVPN exit');
        menu.addMenuItem(this.item);
        const submenu = this.item.menu;
        // The Sandboxes viewport owns scrolling.
        submenu.actor.set_mouse_scrolling(false);
        submenu.actor.set_touch_scrolling(false);
        const prompt = 'Find a country by name or code';
        this._entry = new St.Entry({can_focus: true, x_expand: true, hint_text: prompt, accessible_name: prompt});
        row(submenu).add_child(this._entry);
        this._entry.clutter_text.connect('text-changed', () => this._renderResults());
        this._selectionLabel = text(submenu, '', true);
        this._switch = action(submenu, 'Find working exit', () => this._selectExit(), false);
        this._message = text(submenu, '', true);
        this._resultsLabel = text(submenu, '', true);
        this._retry = action(submenu, 'Reload list', () => this._loadCatalogue(), true);
        this._results = new PopupMenu.PopupMenuSection();
        submenu.addMenuItem(this._results);
        this._renderResults();
        this._updateControls();
        this.item.menu.connect('open-state-changed', (_submenu, open) => {
            if (open && this._countries === null && !this._load && !this._loadError)
                this._loadCatalogue();
        });
        this.item.connect('destroy', () => {
            this._destroyed = true;
            this._load?.cancel();
        });
    }

    updateAvailability(canSwitch) {
        this._canSwitch = canSwitch;
        this._updateControls();
    }

    _updateResult(country, button) {
        button.checked = country === this._country;
        setEnabled(button, !this._busy);
    }

    _updateControls() {
        setEnabled(this._switch, this._canSwitch && !this._busy && this._country !== null);
        this._selectionLabel.label.text = this._country ? `Selected · ${this._country.name}` : 'Choose a country';
        this._message.visible = this._message.label.text.length > 0;
        for (const [country, button] of this._resultButtons)
            this._updateResult(country, button);
    }

    async _loadCatalogue() {
        const load = new Gio.Cancellable();
        this._load = load;
        this._loadError = null;
        this._renderResults();
        try {
            const reply = await this._loadCountries(load);
            if (this._load !== load || load.is_cancelled())
                return;
            if (!Array.isArray(reply?.countries))
                throw new Error('NordVPN catalogue is unavailable');
            this._countries = reply.countries;
        } catch (error) {
            if (this._load === load && !load.is_cancelled())
                this._loadError = error.message;
        } finally {
            if (this._load === load && !load.is_cancelled()) {
                this._load = null;
                this._renderResults();
            }
        }
    }

    _renderResults() {
        this._results.removeAll();
        this._resultButtons = [];
        this._retry.get_parent().visible = this._loadError !== null;
        if (this._loadError !== null) {
            this._resultsLabel.label.text = this._loadError;
            return;
        }
        if (this._countries === null) {
            this._resultsLabel.label.text = 'Loading NordVPN countries…';
            return;
        }
        const query = this._entry.get_text().trim().toLowerCase();
        const matches = this._countries.filter(({name, code}) => name.toLowerCase().includes(query) || code.toLowerCase().startsWith(query));
        if (!matches.length) {
            this._resultsLabel.label.text = 'No matching countries';
            return;
        }
        this._resultsLabel.label.text = `Countries · ${matches.length}`;
        let flags;
        for (const [index, country] of matches.entries()) {
            if (index % FLAG_COLUMNS === 0)
                flags = row(this._results);
            const button = buttonIn(flags, flagLabel(country.code), () => {
                this._country = country;
                this._message.label.text = '';
                this._updateControls();
                if (this._switch.can_focus)
                    this._switch.grab_key_focus();
            }, !this._busy);
            button.accessible_name = country.name;
            button.style = 'padding: 4px 6px;';
            this._updateResult(country, button);
            this._resultButtons.push([country, button]);
        }
    }

    async _selectExit() {
        const country = this._country;
        if (!country || !this._canSwitch || this._busy)
            return;
        this._busy = true;
        this._message.label.text = `Looking for a working exit in ${country.name}…`;
        this._updateControls();
        try {
            const message = await this._findExit(country.code);
            if (!this._destroyed)
                this._message.label.text = message;
        } catch (error) {
            if (!this._destroyed)
                this._message.label.text = error.message;
        } finally {
            if (!this._destroyed) {
                this._busy = false;
                this._updateControls();
            }
        }
    }
}

export default class SandboxExtension extends Extension {
    enable() {
        this._lifetime = new Gio.Cancellable();
        const lifetime = this._lifetime;
        this._appControls = new SandboxApps(lifetime,
            pids => command(lifetime, 'desktop-restore-state', ...pids.map(String)),
            target => launch(lifetime, target),
            apps => {
                this._apps = apps;
                this._renderApps();
            });
        this._fetching = false;
        this._busy = null;
        this._revision = 0;
        this._profiles = null;
        this._apps = null;
        this._observed = Object.create(null);
        this._wireguard = new Map();
        this._targets = new Map();
        this._messages = new Map();
        this._layout = null;
        this._views = new Map();
        this._indicator = new QuickSettings.SystemIndicator();
        this._tile = new QuickSettings.QuickMenuToggle({title: 'Sandboxes', subtitle: 'Checking…', iconName: ICON});
        this._tile.menu.setHeader(ICON, 'Sandboxes', 'VPN controls apply only to the selected sandbox');
        this._section = new PopupMenu.PopupMenuSection();
        this._scroller = new St.ScrollView({
            child: this._section.box,
            hscrollbar_policy: St.PolicyType.NEVER,
            vscrollbar_policy: St.PolicyType.AUTOMATIC,
        });
        this._scroller.set_mouse_scrolling(true);
        this._scroller.set_touch_scrolling(true);
        // Keep PopupMenuSection's menu parenting and signals while capping the
        // height of its contents separately from GNOME's Quick Settings grid.
        this._section.actor = this._scroller;
        this._scroller._delegate = this._section;
        global.stage.connectObject('notify::key-focus', () => {
            const focus = global.stage.get_key_focus();
            if (focus?.has_allocation() && this._section.box.contains(focus))
                ensureActorVisibleInScrollView(this._scroller, focus);
        }, this._scroller);
        this._tile.menu.addMenuItem(this._section);
        this._tile.connect('clicked', () => this._tile.menu.open());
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
        this._tile.destroy();
        this._indicator.destroy();
        this._tile = this._indicator = this._section = this._scroller = null;
    }

    async _refresh() {
        if (this._fetching || this._busy !== null)
            return;
        this._fetching = true;
        const revision = this._revision;
        const lifetime = this._lifetime;
        try {
            const profiles = await command(lifetime, 'desktop-profiles').catch(() => null);
            const observed = Object.create(null);
            const wireguard = new Map();
            for (const profile of profiles ?? []) {
                if (lifetime.is_cancelled())
                    return;
                if (profile.tailscale) {
                    const reply = await command(lifetime, 'ts', profile.name, 'desktop', 'status').catch(() => null);
                    observed[profile.name] = reply?.status ?? null;
                }
                if (profile.wireguard && profile.nordvpn && !lifetime.is_cancelled()) {
                    const reply = await command(lifetime, 'wg', profile.name, 'desktop', 'status').catch(() => null);
                    wireguard.set(profile.name, reply?.status ?? null);
                }
            }
            if (lifetime.is_cancelled() || this._busy !== null || revision !== this._revision)
                return;
            // A transient profile lookup failure must not tear down an open picker.
            this._profiles = profiles ?? this._profiles;
            this._profilesUnavailable = profiles === null;
            this._observed = observed;
            if (profiles !== null)
                this._wireguard = wireguard;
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
        this._busy = {profile, backend: 'ts'};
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

    async _findNordExit(profile, country) {
        if (this._busy !== null || this._profilesUnavailable)
            throw new Error('Sandbox controls are not available');
        const lifetime = this._lifetime;
        this._busy = {profile, backend: 'wg'};
        ++this._revision;
        this._render();
        try {
            const {status, message} = await command(lifetime, 'wg', profile, 'desktop', 'select-working-exit', country);
            if (!lifetime.is_cancelled())
                this._wireguard.set(profile, status);
            return message;
        } finally {
            if (!lifetime.is_cancelled()) {
                this._busy = null;
                this._render();
                this._refresh();
            }
        }
    }

    _setViewport() {
        const workArea = Main.layoutManager.getWorkAreaForMonitor(Main.layoutManager.primaryIndex);
        const scale = St.ThemeContext.get_for_stage(global.stage).scale_factor;
        // Leave the majority of the work area to the Quick Settings controls.
        this._scroller.style = `max-height: ${Math.floor(workArea.height * 0.37 / scale)}px;`;
    }

    _buildLayout() {
        this._setViewport();
        this._views.clear();
        this._section.removeAll();
        for (const profile of this._profiles ?? []) {
            const {name} = profile;
            this._section.addMenuItem(new PopupMenu.PopupSeparatorMenuItem(name));
            const backends = new Set(profile.apps.map(target => target.backend));
            const appRows = profile.apps.map(target => {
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
            const view = {appRows};
            this._views.set(name, view);
            if (profile.netbird)
                text(this._section, 'NetBird configured');
            if (profile.tailscale) {
                view.tailscale = new PopupMenu.PopupMenuSection();
                this._section.addMenuItem(view.tailscale);
            }
            if (profile.wireguard && profile.nordvpn) {
                text(this._section, 'WireGuard · NordVPN');
                view.peer = text(this._section, '', true);
                view.handshake = text(this._section, '');
                view.nordvpn = new NordVpnPicker(this._section,
                    cancellable => command(cancellable, 'wg', name, 'desktop', 'countries'),
                    country => this._findNordExit(name, country));
            } else if (profile.wireguard) {
                text(this._section, 'WireGuard configured');
            }
        }
        if (this._profiles === null)
            text(this._section, 'Could not load sandbox profiles');
    }

    _render() {
        const layout = JSON.stringify(this._profiles);
        if (layout !== this._layout) {
            this._layout = layout;
            this._buildLayout();
        }
        this._tile.visible = this._profiles === null || this._profiles.length > 0;
        this._renderApps();
        for (const [name, view] of this._views) {
            if (view.tailscale)
                this._renderTailscale(name, view);
            if (view.peer)
                this._renderWireguard(name, view);
        }
    }

    _renderApps() {
        const connected = Object.values(this._observed).filter(status => status?.state === 'Running').length;
        this._tile.subtitle = this._profilesUnavailable ? 'Status unavailable' : this._apps === null ? 'App status unavailable' :
            `${this._apps.size} running app${this._apps.size === 1 ? '' : 's'} · ${connected} Tailscale connected`;
        for (const {appRows} of this._views.values()) {
            for (const {item, label, key} of appRows) {
                const running = this._apps?.has(key);
                item.label.text = running ? `${label} · Running` : label;
                item.setSensitive(!this._profilesUnavailable && this._apps !== null && (!running || this._apps.get(key)));
            }
        }
    }

    _renderWireguard(profile, view) {
        const status = this._profilesUnavailable ? null : this._wireguard.get(profile);
        const kernelPeer = status?.kernelPeer;
        const selected = status?.selection;
        const hostname = kernelPeer && selected?.public_key === kernelPeer.public_key && selected.endpoint === kernelPeer.endpoint
            ? selected.hostname : null;
        view.peer.label.text = status ? `Active peer · ${hostname || kernelPeer?.endpoint || 'None observed'}` :
            'WireGuard status unavailable';
        const time = status?.lastHandshakeUnix > 0 ? GLib.DateTime.new_from_unix_local(status.lastHandshakeUnix) : null;
        view.handshake.visible = Boolean(status);
        view.handshake.label.text = time ? `Last handshake · ${time.format('%c')}` : 'No handshake observed';
        view.nordvpn.updateAvailability(this._busy === null && !this._profilesUnavailable);
    }

    _renderTailscale(profile, view) {
        const status = this._observed[profile];
        const busy = this._busy?.profile === profile && this._busy.backend === 'ts';
        const actionable = this._busy === null && !this._targets.has(profile);
        const pending = this._targets.has(profile);
        const content = JSON.stringify([status, busy, actionable, pending, this._messages.get(profile)]);
        if (content === view.tailscaleContent)
            return;
        view.tailscaleContent = content;
        const expanded = view.tailscalePicker?.menu.isOpen;
        view.tailscalePicker = null;
        const section = view.tailscale;
        section.removeAll();
        const state = status?.state;
        if (state === 'Running')
            text(section, 'Tailscale connected');
        else if (state === 'Stopped')
            text(section, 'Disconnected · offline');
        else if (state === 'NeedsLogin' || state === 'NeedsMachineAuth')
            text(section, 'Tailscale sign-in required');
        else if (state === 'Starting')
            text(section, 'Tailscale connecting…');
        else
            text(section, 'Tailscale status unavailable');
        if (busy || pending)
            text(section, 'Waiting for Tailscale confirmation…');
        if (this._messages.has(profile))
            text(section, this._messages.get(profile));
        if (state === 'Stopped')
            action(section, 'Connect', () => this._change(profile, 'connect', null), actionable);
        if (state !== 'Running')
            return;
        action(section, 'Reconnect', () => this._change(profile, 'reconnect', null), actionable);
        const current = status.choices.find(peer => peer.id === status.exit?.id);
        const exit = status.exit ? (current?.label ?? 'Unknown exit') + (status.exit.online ? '' : ' (offline)') : 'Not confirmed';
        const picker = new PopupMenu.PopupSubMenuMenuItem(`Exit node · ${exit}`);
        picker.menu.actor.set_mouse_scrolling(false);
        picker.menu.actor.set_touch_scrolling(false);
        view.tailscalePicker = picker;
        section.addMenuItem(picker);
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
