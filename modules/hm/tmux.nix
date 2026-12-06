{ config, lib, pkgs, cfg-meta, ... }:

let
  inherit (import ../../lib/tmux-status.nix {
    inherit pkgs;
    fastfetch = pkgs.fastfetch-minimal;
    inherit (pkgs) coreutils;
  }) cpuUsageConfig memoryUsageConfig networkTraffic diskSpace;
  inherit (import ../../lib/tmux-bandwhich.nix { inherit pkgs; }) nixosWrapper standaloneHelper installer;
  cfg = config.smind.hm.tmux;
  useStandaloneHelper = cfg.installBandwhichHelper && pkgs.stdenv.hostPlatform.isLinux && (cfg-meta.isStandalone or false);
  toggleStatusWindow = { name, command }: pkgs.writeShellApplication {
    name = "tmux-toggle-${name}";
    runtimeInputs = [ pkgs.tmux ];
    text = ''
      session_id="$(tmux display-message -p '#{session_id}')"
      window_id="$(tmux show-options -qv -t "$session_id" @smind_${name}_window)"
      existing_window_id=""
      if [[ -n "$window_id" ]]; then
        existing_window_id="$(tmux list-windows -t "$session_id" -f "#{==:#{window_id},$window_id}" -F '#{window_id}')"
      fi

      if [[ "$existing_window_id" == "$window_id" ]] && [[ -n "$window_id" ]]; then
        tmux kill-window -t "$window_id"
        tmux set-option -qu -t "$session_id" @smind_${name}_window
      else
        tmux set-option -qu -t "$session_id" @smind_${name}_window
        window_id="$(tmux new-window -P -F '#{window_id}' -t "$session_id:" -n ${lib.escapeShellArg name} ${lib.escapeShellArg command})"
        tmux set-option -q -t "$session_id" @smind_${name}_window "$window_id"
      fi
    '';
  };
  toggleHtop = toggleStatusWindow {
    name = "htop";
    command = lib.getExe pkgs.htop;
  };
  runBandwhich = pkgs.writeShellApplication {
    name = "tmux-run-bandwhich";
    text = ''
      pause_on_error() {
        printf '\nPress Enter to close.\n' >&2
        IFS= read -r _ || true
        exit "$1"
      }

      bandwhich=${lib.getExe pkgs.bandwhich}
      # Prefer the NixOS capability wrapper even on tmux servers with a stale PATH.
      if [[ -x ${nixosWrapper} ]]; then
        bandwhich=${nixosWrapper}
      ${lib.optionalString useStandaloneHelper ''
        elif [[ $UID != 0 && ! -e /etc/NIXOS ]]; then
          bandwhich=${standaloneHelper "$UID"}
          if [[ ! -x $bandwhich ]]; then
            printf '%s\n' 'The Bandwhich helper is not installed for this login.' \
              'Run home-manager switch in a terminal to provision it.' >&2
            pause_on_error 1
          fi
      ''}
      fi
      "$bandwhich" || {
        status=$?
        printf '\nBandwhich failed (exit %d):\n%s\n' "$status" "$bandwhich" >&2
        pause_on_error "$status"
      }
    '';
  };
  toggleBandwhich = toggleStatusWindow {
    name = "bandwhich";
    command = lib.getExe runBandwhich;
  };
  toggleBtm = toggleStatusWindow {
    name = "btm";
    command = lib.getExe pkgs.bottom;
  };
  toggleDisk = toggleStatusWindow {
    name = "disk";
    command = lib.getExe (pkgs.callPackage ../../lib/tmux-disk-view.nix {
      zfsDevice = "/dev/zfs";
    });
  };
in
{
  options.smind.hm.tmux = {
    enable = lib.mkEnableOption "tmux with custom configuration";
    installBandwhichHelper = lib.mkEnableOption "provision a per-login Bandwhich capability helper during standalone Linux activation";
  };

  config = lib.mkIf cfg.enable {
    home.activation.installBandwhichHelper = lib.mkIf useStandaloneHelper (
      lib.hm.dag.entryBetween [ "linkGeneration" ] [ "writeBoundary" ] ''
        if [[ $UID != 0 && ! -e /etc/NIXOS && ! -x ${nixosWrapper} ]] && ! ${lib.getExe installer} --check; then
          if [[ ! -v DRY_RUN && ! -t 0 ]]; then
            printf '%s\n' 'Bandwhich helper setup deferred: run home-manager switch in a terminal on this host.' >&2
          else
            if [[ $(${lib.getExe' pkgs.coreutils "stat"} -c %u -- /nix/store) != 0 ]]; then
              printf '%s\n' 'The Bandwhich helper requires a trusted, root-owned Nix store.' >&2
              exit 1
            fi
            printf '%s\n' 'Provisioning the tmux Bandwhich helper (CAP_NET_RAW); sudo may ask for authorization.'
            if ! run /usr/bin/sudo -- ${lib.getExe installer} ${lib.escapeShellArg config.home.username}; then
              printf '%s\n' 'Bandwhich helper installation failed. Activate in a terminal as a sudo-authorized login.' >&2
              exit 1
            fi
          fi
        fi
      ''
    );
    programs.tmux = {
      enable = true;
      clock24 = true;
      aggressiveResize = true;
      plugins = with pkgs; [ tmuxPlugins.yank ];

      extraConfig = ''
        set-option -g mouse on
        set -g renumber-windows on

        # Forward OSC 52 clipboard writes to the outer terminal (no general passthrough).
        set -g set-clipboard on

        bind c new-window -c "#{pane_current_path}"
        bind '"' split-window -v -c "#{pane_current_path}"
        bind % split-window -h -c "#{pane_current_path}"

        # Move the current window left/right; keep focus and allow repeated swaps.
        bind -r S-Left swap-window -d -t -1
        bind -r S-Right swap-window -d -t +1

        # Prefer tmux's own terminfo (more accurate capabilities than screen-256color)
        set -g default-terminal "tmux-256color"

        # Truecolor: GNOME Terminal (VTE) typically reports TERM=xterm-256color
        set -as terminal-features ",xterm*:RGB:sync"

        # Extended (CSI u / "fixterms") keys: let applications distinguish
        # modified keys that legacy terminals collapse — Shift+Enter / Ctrl+Enter
        # vs plain Enter, Ctrl+I vs Tab, etc. Needed by agent TUIs (e.g. pi,
        # which uses Shift+Enter for a newline vs Enter to send). `on` forwards
        # them to apps that request the mode; :extkeys advertises the capability
        # upstream. The outer terminal must also support it (ghostty/kitty/
        # wezterm do).
        set -g extended-keys on
        set -as terminal-features ",xterm*:extkeys"
        set -g extended-keys-format csi-u

        # Skip catppuccin window format — we set our own after the plugin loads.
        set -g @catppuccin_window_status_style "none"

        set -g @catppuccin_status_left_separator " "
        set -g @catppuccin_status_right_separator ""
        set -g @catppuccin_status_connect_separator "no"

        run-shell ${pkgs.tmuxPlugins.catppuccin}/share/tmux-plugins/catppuccin/catppuccin.tmux

        # Darken inactive panes while preserving the active pane's terminal background.
        set -g window-style "bg=#08080c"
        set -g window-active-style "bg=terminal"

        # Remove stale hooks and variables from previous config versions
        set-hook -gu client-resized
        set-hook -gu client-attached
        set -gu @_smind_window_status_format_narrow
        set -gu @_smind_window_status_format_wide
        set -gu @_smind_window_status_current_format_narrow
        set -gu @_smind_window_status_current_format_wide
        set -gu @_smind_window_number_style
        set -gu @_smind_window_text_style
        set -gu @_smind_window_text_suffix
        set -gu @_smind_window_current_number_style
        set -gu @_smind_window_current_text_style
        set -gu @_smind_window_current_text_suffix

        # Window tab format variants (## escapes keep format codes for display time).
        # rename-window disables automatic-rename on that window; treat that as a
        # user-set name and show it instead of path:command.
        set -gw @smind_window_label_format "#{?automatic-rename,#{b:pane_current_path}:#{pane_current_command},#{window_name}}"
        set -gF @_smind_wfmt_wide \
          "#[fg=#{@thm_crust},bg=#{@thm_overlay_2}] ##I #[fg=#{@thm_fg},bg=#{@thm_surface_0}]##{E:@smind_window_label_format} "
        set -gF @_smind_wfmt_narrow \
          "#[fg=#{@thm_crust},bg=#{@thm_overlay_2}] ##I "
        set -gF @_smind_cfmt_wide \
          "#[fg=#{@thm_crust},bg=#{@thm_mauve}] ##I #[fg=#{@thm_fg},bg=#{@thm_surface_1}]##{E:@smind_window_label_format} "
        set -gF @_smind_cfmt_narrow \
          "#[fg=#{@thm_crust},bg=#{@thm_mauve}] ##I "

        set -gF window-status-format "#{@_smind_wfmt_wide}"
        set -gF window-status-current-format "#{@_smind_cfmt_wide}"

        # Switch between wide/narrow on resize (#{@var} avoids re-expanding #I)
        set-hook -g client-resized[0] \
          'if-shell -F "#{e|<|:#{client_width},80}" \
            "set -Fg window-status-format \"#{@_smind_wfmt_narrow}\" ; set -Fg window-status-current-format \"#{@_smind_cfmt_narrow}\"" \
            "set -Fg window-status-format \"#{@_smind_wfmt_wide}\" ; set -Fg window-status-current-format \"#{@_smind_cfmt_wide}\""'
        set-hook -g client-attached[0] \
          'if-shell -F "#{e|<|:#{client_width},80}" \
            "set -Fg window-status-format \"#{@_smind_wfmt_narrow}\" ; set -Fg window-status-current-format \"#{@_smind_cfmt_narrow}\"" \
            "set -Fg window-status-format \"#{@_smind_wfmt_wide}\" ; set -Fg window-status-current-format \"#{@_smind_cfmt_wide}\""'

        # Status right: usage at 80+ columns; reserve disk space readings for 100+.
        set -g status-interval 5
        set -g status-right-length 100
        bind-key -n MouseDown1Control0 run-shell ${lib.getExe toggleHtop}
        bind-key -n MouseDown1Control1 run-shell ${lib.getExe toggleBandwhich}
        bind-key -n MouseDown1Control2 run-shell ${lib.getExe toggleBtm}
        bind-key -n MouseDown1Control3 run-shell ${lib.getExe toggleDisk}
        set -gF @_custom_status_right "#[fg=#{@thm_fg},bg=#{@thm_surface_0}] #[range=control|2]##(whoami)@##h#[norange] | #[range=control|0] ##(${lib.getExe pkgs.fastfetch-minimal} --config ${cpuUsageConfig})#[norange] | #[range=control|0] ##(${lib.getExe pkgs.fastfetch-minimal} --config ${memoryUsageConfig})#[norange] | #[range=control|1]##(${lib.getExe networkTraffic})#[norange]"
        set -g status-right "#{?#{e|<|:#{client_width},80},,#{E:@_custom_status_right}#{?#{e|<|:#{client_width},100},, | #[range=control|3]#(${lib.getExe diskSpace})#[norange]} }"
      '';
    };
  };
}
