{ pkgs }:

let
  nsmaint = pkgs.writeShellScriptBin "nsmaint" ''
    printf '%s\n' "$*" >> "$NSLAUNCH_TEST_LOG"
    case "$*" in
      desktop-profiles) echo '[{"name":"work","tailscale":true,"netbird":false}]' ;;
      desktop-apps) echo '[{"profile":"work","backend":"ts","app":"Brave"}]' ;;
      desktop-restorable\ *)
        shift
        pid=$(<"$NSLAUNCH_TEST_RESTORE_PID")
        for candidate in "$@"; do
          if [[ $candidate == "$pid" ]]; then
            printf '[{"profile":"work","backend":"ts","appId":"slack","app":"Slack","icon":"utilities-terminal-symbolic","pid":%s}]\n' "$pid"
            exit 0
          fi
        done
        echo '[]'
        ;;
      'ts work desktop status') echo '{"status":{"state":"Running","exit":{"id":"a","online":true},"choices":[{"id":"a","label":"office.test","address":"100.64.1.1","online":true}],"defaultExit":"office"}}' ;;
      *) exit 2 ;;
    esac
  '';
  extension = pkgs.callPackage ../pkg/nslaunch/gnome { inherit nsmaint; };
in
pkgs.runCommand "nslaunch-gnome-runtime" {
  nativeBuildInputs = [ pkgs.dbus pkgs.glib.bin pkgs.jq ];
  FONTCONFIG_FILE = pkgs.makeFontsConf { fontDirectories = [ pkgs.dejavu_fonts ]; };
} ''
  export __EGL_VENDOR_LIBRARY_FILENAMES=${pkgs.mesa}/share/glvnd/egl_vendor.d/50_mesa.json
  timeout 45s dbus-run-session --config-file=${pkgs.dbus}/share/dbus-1/session.conf -- \
    bash ${./nslaunch-gnome-startup.sh} ${pkgs.gnome-shell} \
    ${pkgs.glib.makeSchemaPath pkgs.gnome-shell "gnome-shell-${pkgs.gnome-shell.version}"} \
    ${extension}/share/gnome-shell/extensions/${extension.extensionUuid} \
    ${pkgs.lib.getExe pkgs.foot} ${./nslaunch-gnome-restore.js}
  touch "$out"
''
