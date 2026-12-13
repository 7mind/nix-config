import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import St from 'gi://St';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const BUTTON = 'nslaunch-restore/work/ts/slack';
const NSLAUNCH_UUID = 'nslaunch@7mind.io';

function checkColor(panel) {
    const icon = panel.get_first_child().get_child();
    const theme = icon.get_theme_node();
    const color = theme.get_background_color();
    const [width, height] = icon.get_transformed_size();
    if (color.red !== 0x35 || color.green !== 0x84 || color.blue !== 0xe4 || color.alpha !== 0xff ||
        width <= 0 || Math.abs(width - height) > 1 || theme.get_border_radius(St.Corner.TOPLEFT) < width / 2)
        throw new Error('restore icon is missing its coloured circle');
}

function collectLabels(actor, out = []) {
    if (actor instanceof St.Label && actor.text)
        out.push(actor.text);
    for (const child of actor.get_children?.() ?? [])
        collectLabels(child, out);
    return out;
}

function menuItemByLabel(menu, text) {
    return menu._getMenuItems().find(item => item.label?.text === text) ?? null;
}

export default class RestoreFixture extends Extension {
    enable() {
        const persistent = GLib.getenv('NSLAUNCH_TEST_KEEP_ICON') === 'true';
        const marker = GLib.getenv('NSLAUNCH_TEST_RESTORE_PID');
        let phase = 'waiting';
        let originalPid = null;
        let focusDeadline = 0;
        let reloadDeadline = 0;
        this.source = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 100, () => {
            const windows = global.get_window_actors().map(actor => actor.meta_window).filter(Boolean);
            const matched = windows.find(window => window.get_title() === 'Sandboxed fixture');
            const ordinary = windows.find(window => window.get_title() === 'Ordinary fixture');
            const icon = Main.panel.statusArea[BUTTON];
            if (phase === 'waiting' && matched && ordinary) {
                if (persistent) {
                    if (!icon)
                        return GLib.SOURCE_CONTINUE;
                    originalPid = matched.get_pid();
                    Main.activateWindow(ordinary, global.get_current_time());
                    phase = 'raise';
                } else {
                    if (icon)
                        throw new Error('nslaunch showed an icon before the window was minimized');
                    originalPid = matched.get_pid();
                    matched.minimize();
                    ordinary.minimize();
                    phase = 'minimized';
                }
            } else if (phase === 'raise' && global.display.focus_window === ordinary && icon) {
                if (matched.minimized)
                    throw new Error('the window must already be visible before testing focus');
                icon.get_first_child().emit('clicked', Clutter.BUTTON_PRIMARY);
                focusDeadline = GLib.get_monotonic_time() + 2 * GLib.USEC_PER_SEC;
                phase = 'raising';
            } else if (phase === 'raising' && global.display.focus_window === matched) {
                if (!icon || matched.minimized)
                    throw new Error('nslaunch lost its persistent icon while raising a visible window');
                // Exercise right-click context menu: verify header, Hide, Show, Manage
                icon.get_first_child().emit('clicked', Clutter.BUTTON_SECONDARY);
                if (!icon.menu.isOpen)
                    throw new Error('right-clicking the tray icon did not open its context menu');
                const labels = collectLabels(icon.menu.box);
                if (!labels.includes('Slack') || !labels.some(l => l.includes('work') && l.includes('Tailscale')))
                    throw new Error(`context menu missing app/sandbox header: ${JSON.stringify(labels)}`);
                const hideItem = menuItemByLabel(icon.menu, 'Hide');
                const manageItem = menuItemByLabel(icon.menu, 'Manage "work"…');
                if (!hideItem?.sensitive || !manageItem?.sensitive)
                    throw new Error('Hide or Manage menu item missing/insensitive while window is visible');
                manageItem.activate(null);
                // Reopen right-click menu and trigger Hide
                icon.get_first_child().emit('clicked', Clutter.BUTTON_SECONDARY);
                menuItemByLabel(icon.menu, 'Hide').activate(null);
                focusDeadline = GLib.get_monotonic_time() + 2 * GLib.USEC_PER_SEC;
                phase = 'context-hiding';
            } else if (phase === 'context-hiding' && matched.minimized) {
                icon.get_first_child().emit('clicked', Clutter.BUTTON_SECONDARY);
                const hideItem = menuItemByLabel(icon.menu, 'Hide');
                const showItem = menuItemByLabel(icon.menu, 'Show');
                if (hideItem.sensitive || !showItem?.sensitive)
                    throw new Error('context menu Show/Hide sensitivity wrong while minimized');
                showItem.activate(null);
                focusDeadline = GLib.get_monotonic_time() + 2 * GLib.USEC_PER_SEC;
                phase = 'context-showing';
            } else if (phase === 'context-showing' && !matched.minimized && global.display.focus_window === matched) {
                icon.get_first_child().emit('clicked', Clutter.BUTTON_PRIMARY);
                focusDeadline = GLib.get_monotonic_time() + 2 * GLib.USEC_PER_SEC;
                phase = 'minimizing';
            } else if ((phase === 'context-hiding' || phase === 'context-showing') && GLib.get_monotonic_time() > focusDeadline) {
                throw new Error(`context menu action timed out in phase ${phase}`);
            } else if (phase === 'minimizing' && matched.minimized) {
                if (ordinary.minimized)
                    throw new Error('nslaunch minimized the unrelated window');
                ordinary.minimize();
                phase = 'minimized';
            } else if (phase === 'minimizing' && GLib.get_monotonic_time() > focusDeadline) {
                throw new Error('clicking the frontmost app did not minimize it');
            } else if (phase === 'raising' && GLib.get_monotonic_time() > focusDeadline) {
                throw new Error('clicking the persistent icon did not focus the visible window');
            } else if (phase === 'minimized' && icon) {
                if (!matched.minimized || !ordinary.minimized)
                    throw new Error('test windows both need to be minimized before the restore click');
                checkColor(icon);
                icon.get_first_child().emit('clicked', Clutter.BUTTON_PRIMARY);
                phase = 'restoring';
            } else if (phase === 'restoring' && matched && !matched.minimized && Boolean(icon) === persistent) {
                if (!ordinary.minimized)
                    throw new Error('nslaunch restored the unmatched window');
                matched.delete(global.get_current_time());
                phase = 'closed';
            } else if (phase === 'closed' && !matched && icon) {
                icon.get_first_child().emit('clicked', Clutter.BUTTON_PRIMARY);
                phase = 'reopening';
            } else if (phase === 'reopening' && matched && !matched.minimized && Boolean(icon) === persistent) {
                if (!ordinary.minimized || matched.get_pid() !== originalPid)
                    throw new Error('nslaunch did not restore the window in the original app process');
                matched.delete(global.get_current_time());
                ordinary.delete(global.get_current_time());
                phase = 'closing-again';
            } else if (phase === 'closing-again' && !matched && !ordinary && icon) {
                // GNOME disables non-lock-screen extensions while the screen is locked.
                if (!Main.extensionManager.disableExtension(NSLAUNCH_UUID))
                    throw new Error('test could not disable nslaunch');
                phase = 'disabled';
            } else if (phase === 'disabled' && !icon) {
                if (!Main.extensionManager.enableExtension(NSLAUNCH_UUID))
                    throw new Error('test could not re-enable nslaunch');
                reloadDeadline = GLib.get_monotonic_time() + 4 * GLib.USEC_PER_SEC;
                phase = 'reloaded';
            } else if (phase === 'reloaded') {
                if (!matched && !ordinary && icon) {
                    checkColor(icon);
                    if (persistent) {
                        if (GLib.unlink(marker) !== 0)
                            throw new Error('could not remove the fixture’s running marker');
                        phase = 'unlisted';
                    } else {
                        Gio.Subprocess.new(['kill', '-TERM', String(originalPid)], Gio.SubprocessFlags.NONE);
                        phase = 'quitting';
                    }
                } else if (GLib.get_monotonic_time() > reloadDeadline) {
                    throw new Error('hidden app icon missing after re-enabling nslaunch');
                }
            } else if (phase === 'unlisted' && !icon) {
                GLib.file_set_contents(marker, `${originalPid}\n`);
                phase = 'hidden-start';
            } else if (phase === 'hidden-start' && icon) {
                if (matched)
                    throw new Error('the hidden launch check unexpectedly has a window');
                Gio.Subprocess.new(['kill', '-TERM', String(originalPid)], Gio.SubprocessFlags.NONE);
                phase = 'quitting';
            } else if (phase === 'quitting' && !icon) {
                GLib.file_set_contents(GLib.getenv('NSLAUNCH_TEST_RESTORED'), 'restored the original process and removed its icon on quit\n');
                this.source = 0;
                return GLib.SOURCE_REMOVE;
            }
            return GLib.SOURCE_CONTINUE;
        });
    }

    disable() {
        if (this.source)
            GLib.Source.remove(this.source);
    }
}
