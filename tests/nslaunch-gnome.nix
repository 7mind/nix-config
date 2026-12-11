{ pkgs }:

let
  nsmaint = pkgs.writeShellScriptBin "nsmaint" ''
    printf '%s\n' "$*" >> "$NSLAUNCH_TEST_LOG"
    state="$NSLAUNCH_TEST_LOG.state"
    nord_status() {
      if [ -f "$state.switched" ]; then
        echo '{"status":{"namespace":"vpn-travel","selection":{"hostname":"fr7.nordvpn.test","endpoint":"192.0.2.7:51820","public_key":"fr7"},"kernelPeer":{"endpoint":"192.0.2.7:51820","public_key":"fr7"},"lastHandshakeUnix":1780000000}}'
      else
        echo '{"status":{"namespace":"vpn-travel","selection":"configured default","kernelPeer":{"endpoint":"192.0.2.1:51820","public_key":"default"},"lastHandshakeUnix":null}}'
      fi
    }
    case "$*" in
      desktop-profiles)
        echo '[{"name":"work","tailscale":true,"netbird":false,"apps":[{"profile":"work","backend":"ts","appId":"slack","app":"Slack","icon":"utilities-terminal-symbolic"}]},{"name":"travel","wireguard":true,"nordvpn":true,"apps":[{"profile":"travel","backend":"wg","appId":"brave","app":"Brave","icon":"web-browser-symbolic"}]},{"name":"manual","wireguard":true,"nordvpn":false,"netbird":true,"apps":[]}]' ;;
      desktop-restore-state|desktop-restore-state\ *)
        shift
        running=() windows=()
        report_app() {
          local marker=$1 profile=$2 backend=$3 app_id=$4 app=$5 icon=$6 reopen=$7 persistent=$8 pid target
          shift 8
          [[ -s $marker ]] && read -r pid < "$marker" && kill -0 "$pid" 2>/dev/null || return 0
          target=$(printf '{"profile":"%s","backend":"%s","appId":"%s","app":"%s","icon":"%s","pid":%s,"instance":"fixture:%s","panelIcon":true,"reopenHidden":%s,"showWhileVisible":%s,"trayColor":"#3584E4"}' \
            "$profile" "$backend" "$app_id" "$app" "$icon" "$pid" "$pid" "$reopen" "$persistent")
          running+=("$target")
          for candidate in "$@"; do
            if [[ $candidate == "$pid" ]]; then
              windows+=("$target")
              break
            fi
          done
        }
        report_app "$NSLAUNCH_TEST_RESTORE_PID" work ts slack Slack utilities-terminal-symbolic true "$NSLAUNCH_TEST_KEEP_ICON" "$@"
        report_app "$NSLAUNCH_TEST_BROWSER_PID" travel wg brave Brave web-browser-symbolic false true "$@"
        IFS=,
        printf '{"running":[%s],"windows":[%s]}\n' "''${running[*]}" "''${windows[*]}"
        ;;
      'ts work desktop status'|'ts work desktop reconnect')
        if [[ $* == *reconnect ]]; then sleep .25; fi
        echo '{"status":{"state":"Running","exit":{"id":"a","online":true},"choices":[{"id":"a","label":"office.test","address":"100.64.1.1","online":true}],"defaultExit":"office"}}' ;;
      'wg travel desktop status') nord_status ;;
      'wg travel desktop countries')
        echo '{"countries":[{"code":"au","name":"Australia"},{"code":"br","name":"Brazil"},{"code":"ca","name":"Canada"},{"code":"fr","name":"France"},{"code":"jp","name":"Japan"},{"code":"nl","name":"Netherlands"},{"code":"gb","name":"United Kingdom"}]}' ;;
      'wg travel desktop select-working-exit fr')
        sleep 0.25
        if [ ! -f "$state.retry" ]; then
          echo '{"error":"No usable exit found; selection unchanged"}'
          exit 1
        fi
        touch "$state.switched"
        nord_status | ${pkgs.jq}/bin/jq '.message = "fr7.nordvpn.test selected after WireGuard, HTTPS and DNS checks"' ;;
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
      *) exit 2 ;;
    esac
  '';
  extension = pkgs.callPackage ../pkg/nslaunch/gnome { inherit nsmaint nslaunch; };
in
pkgs.runCommand "nslaunch-gnome-runtime" {
  nativeBuildInputs = [ pkgs.dbus pkgs.glib.bin pkgs.jq ];
  FONTCONFIG_FILE = pkgs.makeFontsConf { fontDirectories = [ pkgs.dejavu_fonts pkgs.noto-fonts-color-emoji ]; };
} ''
  export __EGL_VENDOR_LIBRARY_FILENAMES=${pkgs.mesa}/share/glvnd/egl_vendor.d/50_mesa.json
  for keep_icon in false true; do
    NSLAUNCH_TEST_KEEP_ICON="$keep_icon" timeout 45s dbus-run-session --config-file=${pkgs.dbus}/share/dbus-1/session.conf -- \
      bash ${./nslaunch-gnome-startup.sh} ${pkgs.gnome-shell} \
      ${pkgs.glib.makeSchemaPath pkgs.gnome-shell "gnome-shell-${pkgs.gnome-shell.version}"} \
      ${extension}/share/gnome-shell/extensions/${extension.extensionUuid} \
      ${pkgs.foot}/bin ${./nslaunch-gnome-restore.js} ${./nslaunch-gnome-picker.js}
  done
  touch "$out"
''
