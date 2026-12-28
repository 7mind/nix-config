const [trackerPath] = ARGV;

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

class SignalEmitter {
  constructor() {
    this._handlers = [];
  }
  connectObject(...args) {
    const owner = args.pop();
    for (let i = 0; i < args.length; i += 2) {
      this._handlers.push({ signal: args[i], fn: args[i + 1], owner });
    }
  }
  disconnectObject(owner) {
    this._handlers = this._handlers.filter((h) => h.owner !== owner);
  }
  emit(signal, ...args) {
    for (const h of [...this._handlers]) {
      if (h.signal === signal && this._handlers.includes(h)) {
        h.fn(...args);
      }
    }
  }
}

class FakeWindow extends SignalEmitter {
  constructor({ id, wmClass, title, role = null, resizable = true }) {
    super();
    this._id = id;
    this._wmClass = wmClass;
    this._title = title;
    this._role = role;
    this._resizable = resizable;
    this.makeAboveCalls = 0;
  }
  get_id() { return this._id; }
  get_wm_class() { return this._wmClass; }
  get_title() { return this._title; }
  get_role() { return this._role; }
  allows_resize() { return this._resizable; }
  make_above() { this.makeAboveCalls++; }
  setTitle(title) {
    this._title = title;
    this.emit("notify::title");
  }
}

const display = new SignalEmitter();
const windowManager = new SignalEmitter();
const existingActors = [];

globalThis.global = {
  display,
  window_manager: windowManager,
  get_window_actors: () => existingActors,
};

const { WindowTracker } = await import(`file://${trackerPath}`);

let changeCalls = 0;
const tracker = new WindowTracker("vicinae", () => { changeCalls++; });
tracker.enable();

// 1. Wayland Notes window pinned immediately, not tracked as launcher
const waylandNotes = new FakeWindow({
  id: 1,
  wmClass: "vicinae",
  title: "Vicinae Notes — Untitled Note",
  role: null,
  resizable: true,
});
display.emit("window-created", display, waylandNotes);
waylandNotes.emit("shown");
assert(waylandNotes.makeAboveCalls === 1, `Expected Wayland Notes pinned once, got ${waylandNotes.makeAboveCalls}`);
assert(!tracker.windowIds.includes(1), "Wayland Notes must not be tracked as launcher");

// 2. Late-titled Wayland Notes window pinned exactly once on first matching title
const lateNotes = new FakeWindow({
  id: 2,
  wmClass: "vicinae",
  title: "",
  role: null,
  resizable: true,
});
display.emit("window-created", display, lateNotes);
lateNotes.emit("shown");
assert(lateNotes.makeAboveCalls === 0, "Empty-titled window must not be pinned before title arrives");
lateNotes.setTitle("Vicinae Notes — Scratch");
assert(lateNotes.makeAboveCalls === 1, `Expected late-titled Notes pinned once, got ${lateNotes.makeAboveCalls}`);
lateNotes.setTitle("Vicinae Notes — Edited");
assert(lateNotes.makeAboveCalls === 1, `Subsequent title change must not re-pin, got ${lateNotes.makeAboveCalls}`);
assert(!tracker.windowIds.includes(2), "Late-titled Notes must not be tracked as launcher");

// 3. X11/XWayland Notes window matched by role regardless of title
const x11Notes = new FakeWindow({
  id: 3,
  wmClass: "vicinae",
  title: "My Note",
  role: "vicinae-notes",
  resizable: true,
});
display.emit("window-created", display, x11Notes);
x11Notes.emit("shown");
assert(x11Notes.makeAboveCalls === 1, `Expected X11 Notes pinned once, got ${x11Notes.makeAboveCalls}`);

// 4. Non-Notes Vicinae windows and non-Vicinae windows not pinned; launcher still tracked
const settings = new FakeWindow({ id: 4, wmClass: "vicinae", title: "Vicinae Settings", resizable: true });
const keybinds = new FakeWindow({ id: 5, wmClass: "vicinae", title: "Vicinae Keybind Settings", resizable: true });
const notesSettings = new FakeWindow({ id: 10, wmClass: "vicinae", title: "Vicinae Notes Settings", resizable: true });
const aiChat = new FakeWindow({ id: 6, wmClass: "vicinae", title: "AI Chat — Vicinae", resizable: true });
const launcher = new FakeWindow({ id: 7, wmClass: "vicinae", title: "Vicinae Launcher", resizable: false });
const firefox = new FakeWindow({ id: 8, wmClass: "firefox", title: "Vicinae Notes — tab", resizable: true });
for (const win of [settings, keybinds, notesSettings, aiChat, launcher, firefox]) {
  display.emit("window-created", display, win);
  win.emit("shown");
}
for (const win of [settings, keybinds, notesSettings, aiChat, launcher, firefox]) {
  assert(win.makeAboveCalls === 0, `Non-Notes window ${win.get_title()} must not be pinned`);
}
assert(tracker.windowIds.includes(7), "Launcher window must remain tracked");
assert(changeCalls === 1, `Expected 1 launcher tracking change, got ${changeCalls}`);

// 5. disable() disconnects watchers and re-enable() does not re-pin a previously pinned Notes window
const afterDisable = new FakeWindow({ id: 9, wmClass: "vicinae", title: "", resizable: true });
display.emit("window-created", display, afterDisable);
afterDisable.emit("shown");
tracker.disable();
afterDisable.setTitle("Vicinae Notes — After Disable");
assert(afterDisable.makeAboveCalls === 0, "disable() must disconnect title watchers");

existingActors.push({ meta_window: waylandNotes });
tracker.enable();
assert(waylandNotes.makeAboveCalls === 1, "Re-enabling tracker must not re-pin an already-pinned Notes window");
tracker.disable();

print("PASS Vicinae Notes pin: Wayland, late-titled, X11 role, exclusions, launcher tracking, disable cleanup, and no re-pin on re-enable");
