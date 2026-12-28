final: prev:
let
  uuid = "vicinae@dagimg-dot";
  patchVicinae = ext:
    assert ext.version == "14";
    ext.overrideAttrs (old: {
      nativeBuildInputs = (old.nativeBuildInputs or [ ]) ++ [ final.python3 ];
      postInstall = (old.postInstall or "") + ''
        python3 - "$out/share/gnome-shell/extensions/${uuid}" <<'PY'
import pathlib
import sys

root = pathlib.Path(sys.argv[1])

def replace_once(path, before, after):
    source = path.read_text()
    assert source.count(before) == 1, f"{path}: expected 1 match for {before!r}, found {source.count(before)}"
    path.write_text(source.replace(before, after, 1))

window_utils = root / "utils/window-utils.js"
replace_once(
    window_utils,
    """const isTargetWindow = (window, appClass = "vicinae") => {
  if (!window) return false;

  const wmClass = window.get_wm_class();
  if (!wmClass) return false;

  const lowerWmClass = wmClass.toLowerCase();
  const lowerAppClass = appClass.toLowerCase();

  if (!lowerWmClass.includes(lowerAppClass) && !lowerAppClass.includes(lowerWmClass)) {
    return false;
  }

  return !window.allows_resize();
};""",
    """const matchesAppClass = (window, appClass = "vicinae") => {
  if (!window) return false;

  const wmClass = window.get_wm_class();
  if (!wmClass) return false;

  const lowerWmClass = wmClass.toLowerCase();
  const lowerAppClass = appClass.toLowerCase();

  return lowerWmClass.includes(lowerAppClass) || lowerAppClass.includes(lowerWmClass);
};

const isTargetWindow = (window, appClass = "vicinae") => {
  if (!matchesAppClass(window, appClass)) return false;

  return !window.allows_resize();
};

const isNotesWindow = (window, appClass = "vicinae") => {
  if (!matchesAppClass(window, appClass)) return false;

  if (window.get_role?.() === "vicinae-notes") return true;

  const title = window.get_title() || "";
  return title === "Vicinae Notes" || title.startsWith("Vicinae Notes — ");
};""",
)
replace_once(
    window_utils,
    """  isMaximized,
  isTargetWindow,
  maximize,""",
    """  isMaximized,
  isNotesWindow,
  isTargetWindow,
  matchesAppClass,
  maximize,""",
)

window_tracker = root / "core/launcher/window-tracker.js"
replace_once(
    window_tracker,
    'import { isTargetWindow } from "../../utils/window-utils.js";',
    """import { isNotesWindow, isTargetWindow, matchesAppClass } from "../../utils/window-utils.js";

const pinnedNotesWindows = /* @__PURE__ */ new WeakSet();""",
)
replace_once(
    window_tracker,
    """  trackedWindows = /* @__PURE__ */ new Set();
  pendingWindows = /* @__PURE__ */ new Set();""",
    """  trackedWindows = /* @__PURE__ */ new Set();
  pendingWindows = /* @__PURE__ */ new Set();
  titleWatchedWindows = /* @__PURE__ */ new Set();
  titleWatchOwner = {};""",
)
replace_once(
    window_tracker,
    """            const windowId = actor.meta_window?.get_id();
            if (windowId && this.trackedWindows.has(windowId)) {
              this.trackedWindows.delete(windowId);
              this.onChange();
              logger.debug(
                `WindowTracker: Untracking destroyed window ''${windowId}`
              );
            }""",
    """            const metaWindow = actor.meta_window;
            const windowId = metaWindow?.get_id();
            if (metaWindow && this.titleWatchedWindows.has(metaWindow)) {
              metaWindow.disconnectObject(this.titleWatchOwner);
              this.titleWatchedWindows.delete(metaWindow);
            }
            if (windowId && this.trackedWindows.has(windowId)) {
              this.trackedWindows.delete(windowId);
              this.onChange();
              logger.debug(
                `WindowTracker: Untracking destroyed window ''${windowId}`
              );
            }""",
)
replace_once(
    window_tracker,
    """    for (const window of this.pendingWindows) window.disconnectObject(this);
    this.pendingWindows.clear();

    this.trackedWindows.clear();""",
    """    for (const window of this.pendingWindows) window.disconnectObject(this);
    this.pendingWindows.clear();

    for (const window of this.titleWatchedWindows) window.disconnectObject(this.titleWatchOwner);
    this.titleWatchedWindows.clear();

    this.trackedWindows.clear();""",
)
replace_once(
    window_tracker,
    """  handleNewWindow(window) {
    try {
      const wmClass = window.get_wm_class();
      const title = window.get_title();
      const windowId = window.get_id();

      if (!wmClass || !title || windowId <= 0) {
        return;
      }

      if (isTargetWindow(window, this.appClass)) {
        if (!this.trackedWindows.has(windowId)) {
          this.trackedWindows.add(windowId);
          this.onChange();

          logger.debug(
            `WindowTracker: Tracking new window ''${windowId} (''${wmClass})`
          );
        }
      }
    } catch (error) {""",
    """  maybePinNotesWindow(window) {
    const windowId = window.get_id();
    if (!windowId || windowId <= 0 || pinnedNotesWindows.has(window)) {
      return false;
    }
    if (!isNotesWindow(window, this.appClass)) {
      return false;
    }
    window.make_above?.();
    pinnedNotesWindows.add(window);
    if (this.titleWatchedWindows.has(window)) {
      window.disconnectObject(this.titleWatchOwner);
      this.titleWatchedWindows.delete(window);
    }
    logger.debug(`WindowTracker: Pinned Notes window ''${windowId} above other windows`);
    return true;
  }

  watchNotesWindow(window) {
    if (!matchesAppClass(window, this.appClass)) {
      return;
    }
    if (this.maybePinNotesWindow(window)) {
      return;
    }
    if (this.titleWatchedWindows.has(window)) {
      return;
    }
    this.titleWatchedWindows.add(window);
    window.connectObject(
      "notify::title",
      () => this.maybePinNotesWindow(window),
      "unmanaged",
      () => {
        window.disconnectObject(this.titleWatchOwner);
        this.titleWatchedWindows.delete(window);
      },
      this.titleWatchOwner
    );
  }

  handleNewWindow(window) {
    try {
      const wmClass = window.get_wm_class();
      const title = window.get_title();
      const windowId = window.get_id();

      if (!wmClass || windowId <= 0) {
        return;
      }

      if (title && isTargetWindow(window, this.appClass)) {
        if (!this.trackedWindows.has(windowId)) {
          this.trackedWindows.add(windowId);
          this.onChange();

          logger.debug(
            `WindowTracker: Tracking new window ''${windowId} (''${wmClass})`
          );
        }
      } else {
        this.watchNotesWindow(window);
      }
    } catch (error) {""",
)
PY
      '';
    });
in
{
  gnome50Extensions = prev.gnome50Extensions // {
    ${uuid} = patchVicinae prev.gnome50Extensions.${uuid};
  };
  gnome51Extensions = prev.gnome51Extensions // {
    ${uuid} = patchVicinae prev.gnome51Extensions.${uuid};
  };
  gnomeExtensions = prev.gnomeExtensions // {
    vicinae = patchVicinae prev.gnomeExtensions.vicinae;
  };
}
