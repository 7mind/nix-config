import Gio from 'gi://Gio';
import {ExtensionState, ExtensionType} from 'resource:///org/gnome/shell/misc/extensionUtils.js';
import {collectFromDatadirs} from 'resource:///org/gnome/shell/misc/fileUtils.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {PopupMenuItem} from 'resource:///org/gnome/shell/ui/popupMenu.js';

async function refreshExtensions(manager, settings, perUserDir) {
    await manager._initializationPromise;
    await manager._enableExtensionMutex.hold();
    try {
        const active = manager._extensionOrder.slice();
        let discovered = 0;
        let restarted = 0;
        let failed = 0;

        // Unwind Shell patches in reverse order, then reapply them in the original order.
        for (const uuid of active.toReversed())
            await manager._callExtensionDisableWithRebase(uuid);

        for (const uuid of active) {
            if (!manager._getEnabledExtensions().includes(uuid) ||
                !manager._extensionSupportsSessionMode(uuid))
                continue;
            await manager._callExtensionEnable(uuid);
            if (manager.lookup(uuid).state === ExtensionState.ACTIVE)
                restarted++;
            else
                failed++;
        }

        const registered = [];
        const allowUser = settings.get_boolean('allow-extension-installation');
        for (const {file: dir, info} of collectFromDatadirs('extensions', allowUser)) {
            const uuid = info.get_name();
            if (info.get_file_type() !== Gio.FileType.DIRECTORY || manager.lookup(uuid))
                continue;
            const type = dir.has_prefix(perUserDir) ? ExtensionType.PER_USER : ExtensionType.SYSTEM;
            try {
                registered.push(manager.createExtensionObject(uuid, dir, type));
                discovered++;
            } catch (error) {
                console.warn(`Could not discover GNOME extension ${uuid}: ${error.message}`);
                failed++;
            }
        }

        registered.sort((a, b) => manager._compareExtensions(a, b));
        for (const extension of registered) {
            await manager.loadExtension(extension);
            if (extension.state === ExtensionState.ERROR)
                failed++;
        }

        return {discovered, restarted, failed};
    } finally {
        manager._enableExtensionMutex.release();
    }
}

export default class RefreshExtensions extends Extension {
    _item = null;
    _refreshing = false;
    _disconnectSetup = null;

    enable() {
        const quickSettings = Main.panel.statusArea.quickSettings;
        if (quickSettings._system) {
            this._addAction(quickSettings._system._systemItem.menu);
            return;
        }

        // The system indicator is inserted after Quick Settings' async startup imports.
        const indicators = quickSettings._indicators;
        const id = indicators.connect('child-added', (_box, child) => {
            if (child !== quickSettings._system)
                return;
            this._disconnectSetup();
            try {
                this._addAction(child._systemItem.menu);
            } catch (error) {
                Main.notifyError('Could not add Refresh Extensions', error.message);
            }
        });
        this._disconnectSetup = () => {
            indicators.disconnect(id);
            this._disconnectSetup = null;
        };
    }

    _addAction(menu) {
        const position = menu._getMenuItems().findIndex(item => item.label?.text === _('Log Out…'));
        if (position === -1)
            throw new Error('Refresh Extensions could not find the Log Out action');

        this._item = new PopupMenuItem('Refresh Extensions');
        this._item.setSensitive(!this._refreshing);
        this._item.connect('activate', () => this._refresh());
        menu.addMenuItem(this._item, position);
    }

    disable() {
        this._disconnectSetup?.();
        this._item?.destroy();
        this._item = null;
    }

    async _refresh() {
        if (this._refreshing || !Main.sessionMode.allowSettings)
            return;

        this._refreshing = true;
        try {
            this._item.setSensitive(false);
            Main.panel.closeQuickSettings();
            const {discovered, restarted, failed} = await refreshExtensions(
                Main.extensionManager, global.settings, Gio.File.new_for_path(global.userdatadir));
            const details = `${discovered} discovered · ${restarted} restarted`;
            const result = failed ? `${details} · ${failed} failed` : details;
            Main.notify('Extensions refreshed', `${result}\nChanged extension code may still require logging out.`);
        } catch (error) {
            Main.notifyError('Could not refresh extensions', error.message);
        } finally {
            this._refreshing = false;
            this._item?.setSensitive(true);
        }
    }
}
