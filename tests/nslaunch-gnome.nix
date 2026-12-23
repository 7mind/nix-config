{ pkgs }:

let
  nsmaint = pkgs.writeShellScriptBin "nsmaint" ''
    printf '%s\n' "$*" >> "$NSLAUNCH_TEST_LOG"
    case "$*" in
      desktop-profiles)
        echo '[{"name":"work","source":"declarative","trayColor":"#3584E4","tailscale":true,"netbird":false,"wireguard":false,"nordvpn":false,"apps":[{"profile":"work","backend":"ts","appId":"slack","app":"Slack","icon":"utilities-terminal-symbolic","trayColor":"#3584E4"}]},{"name":"travel","source":"dynamic","trayColor":"#26A269","tailscale":false,"netbird":false,"wireguard":true,"nordvpn":true,"apps":[{"profile":"travel","backend":"wg","appId":"brave","app":"Brave","icon":"web-browser-symbolic","trayColor":"#26A269"},{"profile":"travel","backend":"wg","appId":"zoom","app":"Zoom","icon":"camera-video-symbolic","trayColor":"#26A269"}]}]' ;;
      catalog)
        echo '{"dynamicEnabled":true,"backends":[{"id":"ts","label":"Tailscale"},{"id":"wg","label":"NordVPN (WireGuard)"}],"palette":["#3584E4","#26A269"],"apps":[{"id":"brave","name":"Brave","icon":"web-browser-symbolic","defaultEnabled":true}]}' ;;
      stop-app\ *)
        echo '{"stopped":1}' ;;
      desktop-restore-state|desktop-restore-state\ *)
        shift
        running=() windows=()
        report_app() {
          local marker=$1 profile=$2 backend=$3 app_id=$4 app=$5 icon=$6 reopen=$7 persistent=$8 source=$9 start_hidden=''${10} color=''${11} pid target
          shift 11
          [[ -s $marker ]] && read -r pid < "$marker" && kill -0 "$pid" 2>/dev/null || return 0
          target=$(printf '{"profile":"%s","backend":"%s","appId":"%s","app":"%s","icon":"%s","pid":%s,"instance":"fixture:%s","panelIcon":true,"reopenHidden":%s,"showWhileVisible":%s,"trayColor":"%s","source":"%s","startHidden":%s}' \
            "$profile" "$backend" "$app_id" "$app" "$icon" "$pid" "$pid" "$reopen" "$persistent" "$color" "$source" "$start_hidden")
          running+=("$target")
          for candidate in "$@"; do
            if [[ $candidate == "$pid" ]]; then
              windows+=("$target")
              break
            fi
          done
        }
        report_app "$NSLAUNCH_TEST_RESTORE_PID" work ts slack Slack utilities-terminal-symbolic true "$NSLAUNCH_TEST_KEEP_ICON" declarative false '#3584E4' "$@"
        report_app "$NSLAUNCH_TEST_BROWSER_PID" travel wg brave Brave web-browser-symbolic false true dynamic "''${NSLAUNCH_TEST_START_HIDDEN:-false}" '#26A269' "$@"
        report_app "$NSLAUNCH_TEST_SECOND_PID" travel wg zoom Zoom camera-video-symbolic false true dynamic false '#26A269' "$@"
        IFS=,
        printf '{"running":[%s],"windows":[%s]}\n' "''${running[*]}" "''${windows[*]}"
        ;;
      *) exit 2 ;;
    esac
  '';
  nslaunch = pkgs.writeShellScriptBin "nslaunch" ''
    echo "launch: $*" >> "$NSLAUNCH_TEST_LOG"
    case "$*" in
      'ts work slack') exec ${pkgs.foot}/bin/footclient --server-socket="$NSLAUNCH_TEST_RESTORE_SOCKET" \
        --no-wait --title='Sandboxed fixture' sleep infinity ;;
      'wg travel brave')
        printf '%s\n' "$$" > "$NSLAUNCH_TEST_BROWSER_PID"
        exec ${pkgs.foot}/bin/foot --title='Launched browser fixture' sleep infinity ;;
      'wg travel zoom')
        printf '%s\n' "$$" > "$NSLAUNCH_TEST_SECOND_PID"
        exec ${pkgs.foot}/bin/foot --title='Launched second fixture' sleep infinity ;;
      *) exit 2 ;;
    esac
  '';
  nslaunchManager = pkgs.writeShellScriptBin "nslaunch-manager" ''
    if [ "$#" -eq 0 ]; then
      echo "manager: open" >> "$NSLAUNCH_TEST_LOG"
    else
      echo "manager: $*" >> "$NSLAUNCH_TEST_LOG"
    fi
  '';
  extension = pkgs.callPackage ../pkg/nslaunch/gnome { inherit nsmaint nslaunch nslaunchManager; };
  realManager = pkgs.callPackage ../pkg/nslaunch/manager { inherit nsmaint nslaunch; };
in
pkgs.runCommand "nslaunch-gnome-runtime" {
  nativeBuildInputs = [ pkgs.dbus pkgs.glib.bin pkgs.jq ];
  FONTCONFIG_FILE = pkgs.makeFontsConf { fontDirectories = [ pkgs.dejavu_fonts pkgs.noto-fonts-color-emoji ]; };
  NSLAUNCH_TEST_MANAGER = pkgs.lib.getExe realManager;
} ''
  export __EGL_VENDOR_LIBRARY_FILENAMES=${pkgs.mesa}/share/glvnd/egl_vendor.d/50_mesa.json
  run_test() {
    NSLAUNCH_TEST_MODE="$1" NSLAUNCH_TEST_KEEP_ICON="$2" timeout 45s \
      dbus-run-session --config-file=${pkgs.dbus}/share/dbus-1/session.conf -- \
      bash ${./nslaunch-gnome-startup.sh} ${pkgs.gnome-shell} \
      ${pkgs.glib.makeSchemaPath pkgs.gnome-shell "gnome-shell-${pkgs.gnome-shell.version}"} \
      ${extension}/share/gnome-shell/extensions/${extension.extensionUuid} \
      ${pkgs.foot}/bin ${./nslaunch-gnome-restore.js} ${./nslaunch-gnome-picker.js}
  }
  run_test panel false
  NSLAUNCH_TEST_START_HIDDEN=true run_test panel true
  run_test placement false
  touch "$out"
''
