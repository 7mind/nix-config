{ pkgs }:

let
  shell = pkgs.gnome-shell;
  refresh = pkgs.callPackage ../pkg/gnome-extension-refresh { };
in
pkgs.runCommand "gnome-extension-refresh-runtime" {
  nativeBuildInputs = [ pkgs.dbus pkgs.glib.bin ];
} ''
  __EGL_VENDOR_LIBRARY_FILENAMES=${pkgs.mesa}/share/glvnd/egl_vendor.d/50_mesa.json \
    timeout 45s dbus-run-session --config-file=${pkgs.dbus}/share/dbus-1/session.conf -- \
    bash ${./gnome-extension-refresh.sh} ${shell} \
    ${pkgs.glib.makeSchemaPath shell "gnome-shell-${shell.version}"} \
    ${refresh}/share/gnome-shell/extensions/${refresh.extensionUuid}
  touch "$out"
''
