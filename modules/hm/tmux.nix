{ config, lib, pkgs, ... }:

let
  cfg = config.smind.hm.tmux;
  host = config.smind.hm.globals;
  inherit (pkgs.stdenv.hostPlatform) isLinux;
  inherit (import ../../lib/tmux-status.nix {
    inherit pkgs;
    fastfetch = pkgs.fastfetch-minimal;
    inherit (pkgs) coreutils;
  }) cpuUsageConfig memoryUsageConfig networkTraffic diskSpace gpuSampleFile gpuNvidiaSmiPaths mkGpuUsage mkStatusSampler;
  bandwhichWrapper = "/run/wrappers/bin/bandwhich";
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
      # The host provides the wrapper independently of the tmux server's PATH.
      if [[ -x ${bandwhichWrapper} ]]; then
        bandwhich=${bandwhichWrapper}
      ${lib.optionalString pkgs.stdenv.hostPlatform.isLinux ''
        elif [[ $UID != 0 ]]; then
          printf '%s\n' 'No executable Bandwhich wrapper for this login at ${bandwhichWrapper}.' \
            'Provision it with NixOS or System Manager (docs/standalone-home-manager.md).' >&2
          pause_on_error 1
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
  gpuEnabled = isLinux && cfg.gpu.enable;
  gpuStatusMinWidth = 112;
  gpuUsage = mkGpuUsage {
    nvtop = defaultNvtop;
    nvidiaSmiPaths = gpuNvidiaSmiPaths;
    sampleFile = gpuSampleFile;
    drmDirectory = "/sys/class/drm";
  };
  gpuStatus = lib.optionalString gpuEnabled "#{?#{e|<|:#{client_width},${toString gpuStatusMinWidth}},, | #[range=control|4]󰢮 #{@_smind_gpu_usage}#[norange]}";
  statusIntervalSeconds = 5;
  statusSampler = mkStatusSampler {
    gpuUsage = if gpuEnabled then gpuUsage else null;
    intervalSeconds = statusIntervalSeconds;
  };
  ubuntuNvml = "/usr/lib/${pkgs.stdenv.hostPlatform.parsed.cpu.name}-linux-gnu/libnvidia-ml.so.1";
  defaultNvtop = pkgs.writeShellApplication {
    name = "nvtop";
    text = ''
      # Supply only Ubuntu's host NVML, from inside the command run by sudo.
      if [[ ! -r /run/opengl-driver/lib/libnvidia-ml.so.1 && -r ${ubuntuNvml} ]]; then
        export LD_PRELOAD=${ubuntuNvml}
      fi
      exec ${lib.getExe pkgs.nvtop} "$@"
    '';
  };
  toggleNvtop = toggleStatusWindow {
    name = "nvtop";
    command = lib.getExe (
      import ../../lib/tmux-nvtop.nix {
        inherit pkgs;
        inherit (cfg.gpu) package;
        hostAdminPath = if toString cfg.gpu.package == toString defaultNvtop
          then (import ../../lib/tmux-nvtop-admin.nix { inherit pkgs; }).path
          else null;
        sudoPaths = [
          "/run/wrappers/bin/sudo"
          "/usr/bin/sudo"
        ];
      }
    );
  };
in
{
  options.smind.hm.tmux = {
    enable = lib.mkEnableOption "tmux with custom configuration";
    gpu = {
      enable = lib.mkEnableOption "the tmux GPU load indicator on Linux" // {
        default = isLinux && !host.isLaptop && (host.hw.nvidia.enable || host.hw.amd.gpu.enable || host.hw.intel.gpu.enable);
        defaultText = lib.literalMD "Enabled on non-laptop Linux hosts that declare NVIDIA, AMD, or Intel GPU support";
      };
      package = lib.mkOption {
        type = lib.types.package;
        default = defaultNvtop;
        defaultText = lib.literalMD "Nixpkgs NVTOP with host NVML lookup for Ubuntu";
        description = "NVTOP package to run via host sudo when the GPU indicator is clicked.";
      };
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = !cfg.gpu.enable || isLinux;
        message = "smind.hm.tmux.gpu.enable requires Linux.";
      }
    ];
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
        # One sampler per server keeps every client's status expansion synchronous.
        set -g status-interval ${toString statusIntervalSeconds}
        set -g status-right-length 100
        set-option -goq @_smind_cpu_usage '  --'
        set-option -goq @_smind_memory_usage '  --'
        set-option -goq @_smind_network_traffic '↓   ? ↑   ?'
        set-option -goq @_smind_disk_space '/      ?'
    ${lib.optionalString gpuEnabled ''
        set-option -goq @_smind_gpu_usage '  --'
    ''}
        set -g @_smind_status_sampler ${lib.getExe statusSampler}
        run-shell -b "${lib.getExe statusSampler} #{q:socket_path} #{pid}"
        bind-key -n MouseDown1Control0 run-shell ${lib.getExe toggleHtop}
        bind-key -n MouseDown1Control1 run-shell ${lib.getExe toggleBandwhich}
        bind-key -n MouseDown1Control2 run-shell ${lib.getExe toggleBtm}
        bind-key -n MouseDown1Control3 run-shell ${lib.getExe toggleDisk}
        set -gF @_custom_status_right "#[fg=#{@thm_fg},bg=#{@thm_surface_0}] #[range=control|2]##{user}@##h#[norange] | #[range=control|0] ##{@_smind_cpu_usage}#[norange] | #[range=control|0] ##{@_smind_memory_usage}#[norange] | #[range=control|1]##{@_smind_network_traffic}#[norange]"
        set -g status-right "#{?#{e|<|:#{client_width},80},,#{E:@_custom_status_right}${gpuStatus}#{?#{e|<|:#{client_width},100},, | #[range=control|3]#{@_smind_disk_space}#[norange]} }"
      ''
      + lib.optionalString gpuEnabled ''
        bind-key -n MouseDown1Control4 run-shell ${lib.getExe toggleNvtop}
      '';
    };
  };
}
