import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import St from 'gi://St';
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
        if (GLib.get_monotonic_time() >= deadline)
            throw new Error(typeof message === 'function' ? message() : message);
        await pause(20);
    }
}

function commands() {
    const [, bytes] = GLib.file_get_contents(LOG);
    return new TextDecoder().decode(bytes).trim().split('\n');
}

function displayConfig(method, parameters) {
    const name = 'org.gnome.Mutter.DisplayConfig';
    return new Promise((resolve, reject) => {
        Gio.DBus.session.call(name, '/org/gnome/Mutter/DisplayConfig', name, method, parameters, null,
            Gio.DBusCallFlags.NONE, 3000, null, (bus, result) => {
                try {
                    resolve(bus.call_finish(result).deepUnpack());
                } catch (error) {
                    reject(error);
                }
            });
    });
}

async function testManagerPlacement() {
    const manager = () => global.get_window_actors().map(actor => actor.meta_window)
        .find(window => window?.get_wm_class() === 'io.smind.nslaunch.Manager');
    const {layoutManager} = Main;
    await waitFor(() => !layoutManager._startingUp, 'GNOME Shell did not finish starting');
    const larger = layoutManager.monitors.find(monitor => monitor.width === 1440);
    const smaller = layoutManager.monitors.find(monitor => monitor.width === 480);
    check(larger && smaller, 'The fixture needs two differently sized displays');
    const smallArea = layoutManager.getWorkAreaForMonitor(smaller.index);
    const largeArea = layoutManager.getWorkAreaForMonitor(larger.index);
    const requested = {
        x: largeArea.x + 42, y: largeArea.y + 26,
        width: smallArea.width + 90, height: smallArea.height - 70,
    };
    const matches = (win, rect) => {
        const frame = win?.get_frame_rect();
        return frame && ['x', 'y', 'width', 'height'].every(key => frame[key] === rect[key]);
    };
    const open = async () => {
        const process = Gio.Subprocess.new([GLib.getenv('NSLAUNCH_TEST_MANAGER'), '--sandbox', 'travel'],
            Gio.SubprocessFlags.NONE);
        const exited = new Promise((resolve, reject) => process.wait_check_async(null, (child, result) => {
            try {
                resolve(child.wait_check_finish(result));
            } catch (error) {
                reject(error);
            }
        }));
        exited.catch(logError);
        await waitFor(() => manager()?.mapped, 'The real Manager window did not map');
        return {win: manager(), exited};
    };
    const close = async ({win, exited}) => {
        win.delete(global.get_current_time());
        await waitFor(() => !manager(), 'The real Manager window did not close');
        await exited;
    };

    let app = await open();
    if (app.win.is_maximized())
        app.win.unmaximize();
    app.win.move_to_monitor(larger.index);
    await waitFor(() => app.win.get_monitor() === larger.index, 'The fixture could not move the Manager to the larger display');
    app.win.move_resize_frame(true, requested.x, requested.y, requested.width, requested.height);
    const mismatch = (win, rect) => {
        const {x, y, width, height} = win.get_frame_rect();
        return `got ${[x, y, width, height]}, expected ${JSON.stringify(rect)}`;
    };
    await waitFor(() => matches(app.win, requested),
        () => `The fixture could not resize the Manager: ${mismatch(app.win, requested)}`);
    await close(app);

    app = await open();
    await waitFor(() => matches(app.win, requested), 'Reopening did not restore the saved Manager frame');
    await close(app);

    const [, monitors] = await displayConfig('GetCurrentState', null);
    const at = (width, x, primary) => {
        const [spec, modes] = monitors.find(([, modes]) => modes.some(([, candidate]) => candidate === width));
        const [mode] = modes.find(([, candidate]) => candidate === width);
        return [x, 0, 1.0, 0, primary, [[spec[0], mode, {}]]];
    };
    const configure = async logical => {
        const [serial] = await displayConfig('GetCurrentState', null);
        await displayConfig('ApplyMonitorsConfig', new GLib.Variant('(uua(iiduba(ssa{sv}))a{sv})',
            [serial, 1, logical, {}]));
    };
    const newX = larger.x === 0 ? smaller.width : 0;
    await configure([at(larger.width, newX, false), at(smaller.width, newX === 0 ? larger.width : 0, true)]);
    const movedDisplay = () => layoutManager.monitors.find(monitor => monitor.width === larger.width && monitor.x === newX);
    await waitFor(movedDisplay, 'The saved display did not move');
    app = await open();
    const movedFrame = () => {
        const area = layoutManager.getWorkAreaForMonitor(movedDisplay().index);
        return {...requested, x: area.x + requested.x - largeArea.x, y: area.y + requested.y - largeArea.y};
    };
    await waitFor(() => matches(app.win, movedFrame()),
        () => `Reopening did not follow the saved display: ${mismatch(app.win, movedFrame())}`);
    await close(app);

    await configure([at(smaller.width, 0, true)]);
    await waitFor(() => layoutManager.monitors.length === 1, 'The saved display was not disabled');
    const area = layoutManager.getWorkAreaForMonitor(0);
    app = await open();
    const centered = {x: area.x, y: area.y + Math.floor((area.height - requested.height) / 2),
        width: area.width, height: requested.height};
    await waitFor(() => matches(app.win, centered),
        () => `The Manager did not fit and center on the remaining display: ${mismatch(app.win, centered)}`);
    await close(app);

    // Resident --hidden mode: starts without mapping a window, opens on demand, hides on close, exits on --quit
    const bgProc = Gio.Subprocess.new([GLib.getenv('NSLAUNCH_TEST_MANAGER'), '--hidden'], Gio.SubprocessFlags.NONE);
    let bgExited = false;
    const bgDone = new Promise((resolve, reject) => bgProc.wait_check_async(null, (child, result) => {
        bgExited = true;
        try { resolve(child.wait_check_finish(result)); } catch (error) { reject(error); }
    }));
    bgDone.catch(logError);
    await pause(1200);
    check(!bgExited, 'Manager --hidden exited prematurely instead of staying resident');
    check(!manager(), 'Manager --hidden mapped a window on startup');

    const show1 = Gio.Subprocess.new([GLib.getenv('NSLAUNCH_TEST_MANAGER'), '--sandbox', 'travel'], Gio.SubprocessFlags.NONE);
    await waitFor(() => manager()?.mapped, 'Manager --hidden did not present on second invocation');
    const win1 = manager();
    win1.delete(global.get_current_time());
    await waitFor(() => !manager(), 'Closing resident Manager did not hide its window');
    await pause(300);
    check(!bgExited, 'Closing resident Manager exited the background instance instead of hiding it');

    Gio.Subprocess.new([GLib.getenv('NSLAUNCH_TEST_MANAGER'), '--quit'], Gio.SubprocessFlags.NONE);
    await bgDone;
    check(bgExited, 'Manager --quit did not stop the resident instance');
    void show1;
}

export default class SandboxExtensionFixture extends SandboxExtension {
    enable() {
        super.enable();
        const lifetime = this._lifetime;
        const report = result => {
            if (!lifetime.is_cancelled())
                GLib.file_set_contents(`${LOG}.result`, result);
        };
        const test = GLib.getenv('NSLAUNCH_TEST_MODE') === 'placement' ?
            testManagerPlacement() : this._testHybridTile(lifetime);
        test.then(() => report('ok\n'), error => report(`${error.message}\n${error.stack}\n`));
    }

    async _testHybridTile(lifetime) {
        const restored = GLib.getenv('NSLAUNCH_TEST_RESTORED');
        await waitFor(() => lifetime.is_cancelled() || GLib.file_test(restored, GLib.FileTest.EXISTS),
            'Tray restore fixture did not finish');
        if (lifetime.is_cancelled())
            return;
        await waitFor(() => this._views.has('travel') && this._views.has('work'), 'Sandbox views did not load');
        check(this._newItem.visible, 'New Dynamic Sandbox menu item should be visible when dynamicEnabled is true');

        // 1. Clicking the Quick Settings tile itself launches/focuses the Manager UI
        this._tile.emit('clicked', 1);
        await waitFor(() => commands().includes('manager: open'),
            'Clicking the Sandboxes Quick Settings tile did not launch the Manager');

        // 2. Opening the chevron menu shows compact app launch/focus without inline VPN pickers
        const openMenu = () => {
            Main.panel.statusArea.quickSettings.menu.open();
            this._tile.menu.open();
        };
        const view = this._views.get('travel');
        const browser = view.appRows[0].item;
        const browserIcon = () => Main.panel.statusArea['nslaunch-restore/travel/wg/brave'];
        const browserWindow = () => global.get_window_actors().map(actor => actor.meta_window)
            .find(window => window?.get_title() === 'Launched browser fixture');
        check(!browserIcon() && browser.sensitive, 'A stopped app needs a launcher, not a panel icon');
        const stoppedLabel = browser.label.text;

        openMenu();
        browser.activate(null);
        await waitFor(() => browserIcon() && browserWindow() && browser.label.text !== stoppedLabel,
            'The compact menu launcher did not start Brave and mark it as running');
        const win = browserWindow();
        if (GLib.getenv('NSLAUNCH_TEST_START_HIDDEN') === 'true') {
            await waitFor(() => win.minimized,
                'A startHidden app window was not automatically minimized on initial map');
            // Simulate steal-my-focus-window unminimizing on window-demands-attention right after startup minimize.
            const smfHandler = global.display.connect('window-demands-attention', (_d, w) => {
                Main.activateWindow(w);
            });
            try {
                global.display.emit('window-demands-attention', win);
                await pause(300);
                check(win.minimized, 'steal-my-focus-window unminimized a startHidden window during startup');
            } finally {
                global.display.disconnect(smfHandler);
            }
        } else {
            win.minimize();
        }
        openMenu();
        browser.activate(null);
        await waitFor(() => !win.minimized && global.display.focus_window === win,
            'Activating the running app from the compact menu did not restore its window');
        await pause(400);
        check(!win.minimized, 'A restored startHidden window was unexpectedly minimized again');
        check(browserWindow() === win, 'The menu replaced the running window');

        // 3. Launching a second app in the same sandbox merges both icons into one sandbox icon
        const secondApp = view.appRows[1].item;
        const secondIcon = () => Main.panel.statusArea['nslaunch-restore/travel/wg/zoom'];
        const groupIcon = () => Main.panel.statusArea['nslaunch-restore/sandbox/travel'];
        const secondWindow = () => global.get_window_actors().map(actor => actor.meta_window)
            .find(window => window?.get_title() === 'Launched second fixture');
        const collectLabels = (actor, out = []) => {
            if (actor instanceof St.Label && actor.text)
                out.push(actor.text);
            for (const child of actor.get_children?.() ?? [])
                collectLabels(child, out);
            return out;
        };
        const findButton = (actor, name) => {
            if (actor instanceof St.Button && actor.accessible_name === name)
                return actor;
            for (const child of actor.get_children?.() ?? []) {
                const found = findButton(child, name);
                if (found)
                    return found;
            }
            return null;
        };
        const allMenuItems = menu => menu._getMenuItems().flatMap(item =>
            typeof item._getMenuItems === 'function' ? allMenuItems(item) : [item]);
        const menuItemByText = (menu, text) => allMenuItems(menu)
            .find(item => item.label?.text === text || collectLabels(item).includes(text)) ?? null;

        openMenu();
        secondApp.activate(null);
        await waitFor(() => groupIcon() && !browserIcon() && !secondIcon() && secondWindow(),
            'Running two apps in one sandbox did not merge their panel icons');
        const win2 = secondWindow();
        const groupPanel = groupIcon();
        const groupBox = groupPanel.get_first_child().get_child();
        const groupBadgeIcon = groupBox.get_first_child();
        const groupCount = groupBox.get_last_child();
        const groupColor = groupBadgeIcon.get_theme_node().get_background_color();
        check(groupCount.text === '2', `Expected merged icon count "2", got "${groupCount.text}"`);
        check(groupColor.red === 0x26 && groupColor.green === 0xa2 && groupColor.blue === 0x69,
            'Merged sandbox icon did not use the sandbox trayColor');

        // Left-clicking the merged icon opens the sandbox menu listing both apps
        groupPanel.get_first_child().emit('clicked', Clutter.BUTTON_PRIMARY);
        check(groupPanel.menu.isOpen, 'Left-clicking the merged sandbox icon did not open its menu');
        const groupLabels = collectLabels(groupPanel.menu.box);
        check(groupLabels.includes('travel') && groupLabels.includes('Brave') && groupLabels.includes('Zoom'),
            `Merged menu missing expected labels: ${JSON.stringify(groupLabels)}`);
        check(groupLabels.some(l => l.includes('WireGuard') && l.includes('2 running')),
            `Merged menu subtitle missing backend/count: ${JSON.stringify(groupLabels)}`);

        // Inline Hide button minimizes only Brave
        const hideBraveBtn = findButton(groupPanel.menu.box, 'Hide Brave');
        check(hideBraveBtn && hideBraveBtn.visible, 'Inline Hide Brave button missing');
        hideBraveBtn.emit('clicked', Clutter.BUTTON_PRIMARY);
        await waitFor(() => win.minimized && !win2.minimized,
            'Inline Hide button did not minimize only the selected app');

        // Reopen merged menu, verify Brave shows Minimized, click Brave row to restore it
        groupPanel.get_first_child().emit('clicked', Clutter.BUTTON_PRIMARY);
        check(collectLabels(groupPanel.menu.box).includes('Minimized'),
            'Merged menu did not show Minimized status for hidden app');
        const braveRow = menuItemByText(groupPanel.menu, 'Brave');
        check(braveRow, 'Brave row missing from merged menu');
        braveRow.activate(null);
        check(!groupPanel.menu.isOpen, 'Activating an app row did not close the merged menu');
        await waitFor(() => !win.minimized && global.display.focus_window === win,
            () => `Clicking Brave in the merged menu did not restore and focus its window (minimized=${win.minimized}, focus=${global.display.focus_window?.get_title()}, menuOpen=${groupPanel.menu.isOpen})`);

        // Hide All minimizes both windows in the sandbox
        groupPanel.get_first_child().emit('clicked', Clutter.BUTTON_PRIMARY);
        const hideAllItem = menuItemByText(groupPanel.menu, 'Hide All');
        check(hideAllItem?.sensitive, 'Hide All should be sensitive while windows are visible');
        hideAllItem.activate(null);
        await waitFor(() => win.minimized && win2.minimized,
            'Hide All did not minimize every app window in the sandbox');

        // Manage "<sandbox>"… opens Manager for travel
        groupPanel.get_first_child().emit('clicked', Clutter.BUTTON_PRIMARY);
        check(!menuItemByText(groupPanel.menu, 'Hide All').sensitive,
            'Hide All should be insensitive when all sandbox windows are minimized');
        const manageTravel = menuItemByText(groupPanel.menu, 'Manage "travel"…');
        check(manageTravel?.sensitive, 'Manage "travel"… missing from merged menu');
        manageTravel.activate(null);
        await waitFor(() => commands().includes('manager: --sandbox travel'),
            'Manage "travel"… in merged menu did not launch Manager for travel');

        // Inline Quit Zoom closes Zoom and unmerges back into the single Brave icon
        groupPanel.get_first_child().emit('clicked', Clutter.BUTTON_PRIMARY);
        const quitZoomBtn = findButton(groupPanel.menu.box, 'Quit Zoom');
        check(quitZoomBtn, 'Inline Quit Zoom button missing');
        quitZoomBtn.emit('clicked', Clutter.BUTTON_PRIMARY);
        await waitFor(() => !secondWindow() && !groupIcon() && browserIcon(),
            'Quitting the second app did not unmerge back to a single app panel icon');

        // 4. Quitting the last remaining app removes its panel icon
        win.delete(global.get_current_time());
        await waitFor(() => !browserIcon() && !groupIcon() && browser.label.text === stoppedLabel,
            'A quitting app kept its panel icon or running marker');

        // 5. Footer action "New Dynamic Sandbox…" opens Manager with --new
        openMenu();
        this._newItem.activate(null);
        await waitFor(() => commands().includes('manager: --new'),
            'Activating New Dynamic Sandbox did not launch Manager with --new');
    }
}
