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
      desktop-profiles) echo '[{"name":"work","tailscale":true,"netbird":false},{"name":"travel","wireguard":true,"nordvpn":true},{"name":"manual","wireguard":true,"nordvpn":false,"netbird":true}]' ;;
      desktop-apps)
        if [ -f "$state.apps" ]; then
          echo '[{"profile":"travel","backend":"wg","app":"New app"}]'
        else
          echo '[{"profile":"work","backend":"ts","app":"Brave"}]'
        fi ;;
      desktop-restore-state|desktop-restore-state\ *)
        shift
        if [[ ! -s $NSLAUNCH_TEST_RESTORE_PID ]]; then
          echo '{"running":[],"windows":[]}'
          exit 0
        fi
        read -r pid < "$NSLAUNCH_TEST_RESTORE_PID"
        if ! kill -0 "$pid" 2>/dev/null; then
          echo '{"running":[],"windows":[]}'
          exit 0
        fi
        target=$(printf '{"profile":"work","backend":"ts","appId":"slack","app":"Slack","icon":"utilities-terminal-symbolic","pid":%s,"instance":"fixture:%s","reopenHidden":true,"trayColor":"#3584E4"}' "$pid" "$pid")
        for candidate in "$@"; do
          if [[ $candidate == "$pid" ]]; then
            printf '{"running":[%s],"windows":[%s]}\n' "$target" "$target"
            exit 0
          fi
        done
        printf '{"running":[%s],"windows":[]}\n' "$target"
        ;;
      'ts work desktop status') echo '{"status":{"state":"Running","exit":{"id":"a","online":true},"choices":[{"id":"a","label":"office.test","address":"100.64.1.1","online":true}],"defaultExit":"office"}}' ;;
      'wg travel desktop status') nord_status ;;
      'wg travel desktop countries') echo '{"countries":[{"code":"nl","name":"Netherlands"},{"code":"fr","name":"France"}]}' ;;
      'wg travel desktop exits nl')
        sleep 0.6
        echo '{"exits":[{"hostname":"nl1.nordvpn.test","endpoint":"192.0.2.10:51820"}]}' ;;
      'wg travel desktop exits fr')
        echo '{"exits":[{"hostname":"fr1.nordvpn.test","endpoint":"192.0.2.1:51820"},{"hostname":"fr2.nordvpn.test","endpoint":"192.0.2.12:51820"},{"hostname":"fr3.nordvpn.test","endpoint":"192.0.2.13:51820"},{"hostname":"fr4.nordvpn.test","endpoint":"192.0.2.14:51820"},{"hostname":"fr5.nordvpn.test","endpoint":"192.0.2.15:51820"},{"hostname":"fr6.nordvpn.test","endpoint":"192.0.2.16:51820"},{"hostname":"fr7.nordvpn.test","endpoint":"192.0.2.7:51820"}]}' ;;
      'wg travel desktop select-exit fr fr7.nordvpn.test')
        sleep 0.25
        if [ ! -f "$state.retry" ]; then
          echo '{"error":"Reachability check failed; prior peer restored"}'
          exit 1
        fi
        touch "$state.switched"
        nord_status ;;
      *) exit 2 ;;
    esac
  '';
  nslaunch = pkgs.writeShellScriptBin "nslaunch" ''
    [[ "$*" == 'ts work slack' ]] || exit 2
    exec ${pkgs.foot}/bin/footclient --server-socket="$NSLAUNCH_TEST_RESTORE_SOCKET" \
      --no-wait --title='Sandboxed fixture' sleep infinity
  '';
  extension = pkgs.callPackage ../pkg/nslaunch/gnome { inherit nsmaint nslaunch; };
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
    ${pkgs.foot}/bin ${./nslaunch-gnome-restore.js} ${./nslaunch-gnome-picker.js}
  touch "$out"
''
