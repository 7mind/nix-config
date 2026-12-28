{ pkgs, inputs, touchpadGestures, classicSwitcher, dashIt, dashToDock, vicinae }:
let
  extensionPkgs = ((pkgs.extend (import ../pkg/dim-completed-calendar-events/overlay.nix))
    .extend (import ../pkg/gsconnect/overlay.nix))
    .extend (import ../pkg/vicinae-gnome-extension/overlay.nix);
  quiet = extensionPkgs.callPackage ../pkg/gnome-shortcut-inhibitor { };
  calendar = extensionPkgs.gnome51Extensions."dim-completed-calendar-events@marcinjahn.com";
  gsconnect = extensionPkgs.gnome51Extensions."gsconnect@andyholmes.github.io";
  waveform = pkgs.callPackage ../pkg/hyprwhspr/waveform.nix {
    src = inputs.hyprwhspr;
    shellVersion = pkgs.lib.versions.major pkgs.gnome-shell.version;
  };
  waveformLegacy = waveform.override { shellVersion = "49"; };
in
pkgs.runCommand "gnome-extension-runtime" {
  nativeBuildInputs = [ pkgs.python3 pkgs.dbus pkgs.glib.bin pkgs.xvfb-run ];
} ''
  export HOME="$TMPDIR/home"
  export XDG_DATA_HOME="$TMPDIR/data"
  export XDG_CONFIG_HOME="$TMPDIR/config"
  export XDG_CACHE_HOME="$TMPDIR/cache"
  export XDG_RUNTIME_DIR="$TMPDIR/runtime"
  export XDG_DATA_DIRS="${gsconnect}/share"
  export XDG_CURRENT_DESKTOP=GNOME
  export GSETTINGS_BACKEND=memory
  export LOCALE_ARCHIVE="${pkgs.glibcLocales}/lib/locale/locale-archive"
  export NO_AT_BRIDGE=1
  mkdir -p "$HOME" "$XDG_CONFIG_HOME" "$XDG_CACHE_HOME" "$XDG_RUNTIME_DIR"
  chmod 700 "$XDG_RUNTIME_DIR"
  mkdir -p "$XDG_DATA_HOME/gnome-shell/extensions"
  ln -s ${gsconnect}/share/gnome-shell/extensions/${gsconnect.extensionUuid} \
    "$XDG_DATA_HOME/gnome-shell/extensions/${gsconnect.extensionUuid}"
  xvfb-run -a dbus-run-session --config-file=${pkgs.dbus}/share/dbus-1/session.conf -- \
    python3 ${./gnome-extension-runtime.py} \
    ${pkgs.gnome-shell} ${pkgs.mutter} ${pkgs.gjs}/bin/gjs \
    ${./gnome-extension-runtime.js} ${gsconnect} \
    ${quiet}/share/gnome-shell/extensions/${quiet.extensionUuid}/extension.js \
    ${calendar}/share/gnome-shell/extensions/${calendar.extensionUuid}/extension.js \
    ${gsconnect}/share/gnome-shell/extensions/${gsconnect.extensionUuid}/shell/tooltip.js \
    ${waveform}/share/gnome-shell/extensions/${waveform.extensionUuid}/extension.js
  dash=${dashIt}/share/gnome-shell/extensions/${dashIt.extensionUuid}
  export dock=${dashToDock}/share/gnome-shell/extensions/${dashToDock.extensionUuid}
  check_startup() {
    # The Nix sandbox has no /run/opengl-driver for GLVND to discover.
    __EGL_VENDOR_LIBRARY_FILENAMES=${pkgs.mesa}/share/glvnd/egl_vendor.d/50_mesa.json \
      timeout 45s dbus-run-session --config-file=${pkgs.dbus}/share/dbus-1/session.conf -- \
      bash ${./touchpad-gesture-startup.sh} ${pkgs.gnome-shell} \
      ${pkgs.glib.makeSchemaPath pkgs.gnome-shell "gnome-shell-${pkgs.gnome-shell.version}"} \
      ${classicSwitcher}/share/gnome-shell/extensions/${classicSwitcher.extensionUuid} \
      ${touchpadGestures}/share/gnome-shell/extensions/${touchpadGestures.extensionUuid} \
      ${pkgs.gtk4.dev}/bin/gtk4-demo ${./dash-it-probe.js} "$@"
  }
  check_startup "$dash"
  check_startup "$dock" "$dash"
  check_startup "$dash" "$dock"
  cmp ${waveformLegacy}/share/gnome-shell/extensions/${waveformLegacy.extensionUuid}/extension.js \
    ${waveformLegacy.src}/extension.js
  echo "PASS Waveform Shell 49 artifact: upstream extension.js unchanged"
  ${pkgs.gjs}/bin/gjs -m ${./vicinae-notes-pin.js} \
    ${vicinae}/share/gnome-shell/extensions/${vicinae.extensionUuid}/core/launcher/window-tracker.js
  touch "$out"
''
