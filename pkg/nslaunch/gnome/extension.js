import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Pango from 'gi://Pango';
import St from 'gi://St';
import {ensureActorVisibleInScrollView} from 'resource:///org/gnome/shell/misc/animationUtils.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import * as QuickSettings from 'resource:///org/gnome/shell/ui/quickSettings.js';
import {TrayRestore} from './trayRestore.js';

const MAINT = '@nsmaint@';
const LAUNCH = '@nslaunch@';
const ICON = 'application-x-executable-symbolic';
const REFRESH_SECONDS = 3;
const CONFIRM_MICROSECONDS = 12 * GLib.USEC_PER_SEC;
const PAGE_SIZE = 5;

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

function reopen(cancellable, target) {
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
    case 'connect': return status.state === 'Running';
    case 'disconnect': return status.state === 'Stopped';
    case 'select-exit': return status.exit?.id === target.id;
    }
    return false;
}

class NordVpnPicker {
    constructor(menu, catalogue, switchExit) {
        this._catalogue = catalogue;
        this._switchExit = switchExit;
        this._countries = null;
        this._country = null;
        this._exits = null;
        this._selected = null;
        this._current = null;
        this._page = 0;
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
        this._countryLabel = text(submenu, 'Choose a country');
        this._changeCountry = action(submenu, 'Change country', () => this._setCountry(null), true);
        this._entry = new St.Entry({can_focus: true, x_expand: true});
        row(submenu).add_child(this._entry);
        this._entry.clutter_text.connect('text-changed', () => {
            this._page = 0;
            this._renderResults();
        });
        this._resultsLabel = text(submenu, '', true);
        this._retry = action(submenu, 'Reload list', () => this._loadCatalogue(), true);
        this._results = new PopupMenu.PopupMenuSection();
        submenu.addMenuItem(this._results);
        this._pager = row(submenu);
        this._prev = buttonIn(this._pager, 'Previous', () => this._turnPage(-1));
        this._next = buttonIn(this._pager, 'Next', () => this._turnPage(1));
        this._selectionLabel = text(submenu, '', true);
        this._message = text(submenu, '', true);
        this._switch = action(submenu, 'Switch exit', () => this._selectExit(), false);

        this._updatePrompt();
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

    updateStatus(current, canSwitch) {
        this._current = current;
        this._canSwitch = canSwitch;
        this._updateControls();
    }

    _isCurrent(result) {
        if (!this._current || !result)
            return false;
        if (this._current.hostname)
            return result.hostname === this._current.hostname;
        return result.endpoint === this._current.endpoint;
    }

    _updateResult(result, button) {
        if (this._country) {
            button.label = result.hostname + (this._isCurrent(result) ? ' · Current' : '');
            button.checked = result === this._selected;
        }
        setEnabled(button, !this._busy);
    }

    _updatePrompt() {
        const prompt = this._country ? 'Filter by hostname' : 'Find a country by name or code';
        this._countryLabel.label.text = this._country ? `Country · ${this._country.name}` : 'Choose a country';
        this._changeCountry.get_parent().visible = this._country !== null;
        this._entry.hint_text = prompt;
        this._entry.accessible_name = prompt;
        this._switch.get_parent().visible = this._country !== null;
    }

    _updateControls() {
        setEnabled(this._switch, this._canSwitch && !this._busy && this._selected !== null && !this._isCurrent(this._selected));
        setEnabled(this._changeCountry, !this._busy);
        this._selectionLabel.visible = this._country !== null;
        this._selectionLabel.label.text = this._selected ? `Selected · ${this._selected.hostname}` : 'Select a server';
        this._message.visible = this._message.label.text.length > 0;
        for (const [result, button] of this._resultButtons)
            this._updateResult(result, button);
    }

    _setCountry(country) {
        this._load?.cancel();
        this._load = null;
        this._loadError = null;
        this._country = country;
        this._exits = null;
        this._selected = null;
        this._page = 0;
        this._message.label.text = '';
        this._updatePrompt();
        this._entry.set_text('');
        this._entry.grab_key_focus();
        this._updateControls();
        if (country)
            this._loadCatalogue();
        else
            this._renderResults();
    }

    async _loadCatalogue() {
        const load = new Gio.Cancellable();
        const country = this._country;
        this._load = load;
        this._loadError = null;
        this._renderResults();
        try {
            const reply = await (country ? this._catalogue(load, 'exits', country.code) : this._catalogue(load, 'countries'));
            if (this._load !== load || load.is_cancelled())
                return;
            const list = country ? reply?.exits : reply?.countries;
            if (!Array.isArray(list))
                throw new Error('NordVPN catalogue is unavailable');
            if (country)
                this._exits = list;
            else
                this._countries = list;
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
        this._pager.hide();
        if (this._loadError !== null) {
            this._resultsLabel.label.text = this._loadError;
            return;
        }
        const list = this._country ? this._exits : this._countries;
        if (list === null) {
            this._resultsLabel.label.text = this._country ? 'Loading NordVPN servers…' : 'Loading NordVPN countries…';
            return;
        }
        const query = this._entry.get_text().trim().toLowerCase();
        const matches = this._country
            ? list.filter(({hostname}) => hostname.toLowerCase().includes(query))
            : list.filter(({name, code}) => name.toLowerCase().includes(query) || code.toLowerCase().startsWith(query));
        if (!matches.length) {
            this._resultsLabel.label.text = this._country ? 'No matching servers' : 'No matching countries';
            return;
        }
        const offset = this._page * PAGE_SIZE;
        const page = matches.slice(offset, offset + PAGE_SIZE);
        const kind = this._country ? 'Servers' : 'Countries';
        this._resultsLabel.label.text = `${kind} · ${offset + 1}–${offset + page.length} of ${matches.length}`;
        this._pager.visible = matches.length > PAGE_SIZE;
        setEnabled(this._prev, offset > 0);
        setEnabled(this._next, offset + PAGE_SIZE < matches.length);
        for (const result of page) {
            const label = this._country ? result.hostname : `${result.name} (${result.code.toUpperCase()})`;
            const button = action(this._results, label, () => {
                if (this._country) {
                    this._selected = result;
                    this._message.label.text = '';
                    this._updateControls();
                } else {
                    this._setCountry(result);
                }
            }, !this._busy);
            this._updateResult(result, button);
            this._resultButtons.push([result, button]);
        }
    }

    _turnPage(direction) {
        this._page += direction;
        this._renderResults();
        const focus = global.stage.get_key_focus();
        if (focus === this._prev && !this._prev.reactive)
            this._next.grab_key_focus();
        else if (focus === this._next && !this._next.reactive)
            this._prev.grab_key_focus();
    }

    async _selectExit() {
        const country = this._country;
        const selected = this._selected;
        if (!country || !selected || this._isCurrent(selected) || !this._canSwitch || this._busy)
            return;
        this._busy = true;
        this._message.label.text = 'Switching exit and checking reachability…';
        this._updateControls();
        try {
            await this._switchExit(country.code, selected.hostname);
            if (!this._destroyed)
                this._message.label.text = 'Exit switched and reachability verified';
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
        this._trayRestore = new TrayRestore(lifetime,
            pids => command(lifetime, 'desktop-restore-state', ...pids.map(String)),
            target => reopen(lifetime, target));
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
            vscrollbar_policy: St.PolicyType.NEVER,
        });
        // Keep PopupMenuSection's menu parenting and signals while capping the
        // height of its contents separately from GNOME's Quick Settings grid.
        this._section.actor = this._scroller;
        this._scroller._delegate = this._section;
        global.stage.connectObject('notify::key-focus', () => {
            const focus = global.stage.get_key_focus();
            if (this._hasNord && focus?.has_allocation() && this._section.box.contains(focus))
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
        this._trayRestore.destroy();
        this._trayRestore = null;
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
            const [profiles, apps] = await Promise.all([
                command(lifetime, 'desktop-profiles').catch(() => null),
                command(lifetime, 'desktop-apps').catch(() => null),
            ]);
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
            this._apps = apps;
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

    async _switchNordExit(profile, country, hostname) {
        if (this._busy !== null || this._profilesUnavailable)
            throw new Error('Sandbox controls are not available');
        const lifetime = this._lifetime;
        this._busy = {profile, backend: 'wg'};
        ++this._revision;
        this._render();
        try {
            const {status} = await command(lifetime, 'wg', profile, 'desktop', 'select-exit', country, hostname);
            if (!lifetime.is_cancelled())
                this._wireguard.set(profile, status);
        } finally {
            if (!lifetime.is_cancelled()) {
                this._busy = null;
                this._render();
                this._refresh();
            }
        }
    }

    _setViewport() {
        if (!this._hasNord)
            return;
        const workArea = Main.layoutManager.getWorkAreaForMonitor(Main.layoutManager.primaryIndex);
        const scale = St.ThemeContext.get_for_stage(global.stage).scale_factor;
        // Leave the majority of the work area to the Quick Settings controls.
        this._scroller.style = `max-height: ${Math.floor(workArea.height * 0.37 / scale)}px;`;
    }

    _buildLayout() {
        this._hasNord = Boolean(this._profiles?.some(profile => profile.wireguard && profile.nordvpn));
        this._scroller.vscrollbar_policy = this._hasNord ? St.PolicyType.AUTOMATIC : St.PolicyType.NEVER;
        this._scroller.set_mouse_scrolling(this._hasNord);
        this._scroller.set_touch_scrolling(this._hasNord);
        if (this._hasNord)
            this._setViewport();
        else
            this._scroller.style = '';
        this._views.clear();
        this._section.removeAll();
        for (const profile of this._profiles ?? []) {
            const {name} = profile;
            this._section.addMenuItem(new PopupMenu.PopupSeparatorMenuItem(name));
            const view = {apps: text(this._section, '')};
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
                    (cancellable, ...args) => command(cancellable, 'wg', name, 'desktop', ...args),
                    (country, hostname) => this._switchNordExit(name, country, hostname));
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
        const connected = Object.values(this._observed).filter(status => status?.state === 'Running').length;
        this._tile.subtitle = this._profilesUnavailable ? 'Status unavailable' : this._apps === null ? 'App status unavailable' :
            `${this._apps.length} running app${this._apps.length === 1 ? '' : 's'} · ${connected} Tailscale connected`;
        for (const [name, view] of this._views) {
            const names = this._apps?.filter(app => app.profile === name).map(app => app.app);
            view.apps.label.text = names === undefined ? 'App status unavailable' :
                names.length ? `Running: ${[...new Set(names)].join(', ')}` : 'No apps running';
            if (view.tailscale)
                this._renderTailscale(name, view);
            if (view.peer)
                this._renderWireguard(name, view);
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
        view.nordvpn.updateStatus(kernelPeer ? {endpoint: kernelPeer.endpoint, hostname} : null,
            this._busy === null && !this._profilesUnavailable);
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
        action(section, 'Disconnect', () => this._change(profile, 'disconnect', null), actionable);
        const current = status.choices.find(peer => peer.id === status.exit?.id);
        const exit = status.exit ? (current?.label ?? 'Unknown exit') + (status.exit.online ? '' : ' (offline)') : 'Not confirmed';
        const picker = new PopupMenu.PopupSubMenuMenuItem(`Exit node · ${exit}`);
        if (this._hasNord) {
            picker.menu.actor.set_mouse_scrolling(false);
            picker.menu.actor.set_touch_scrolling(false);
        }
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
