{
  pkgs,
  fastfetch,
  coreutils,
}:

let
  usageConfig =
    module:
    pkgs.writeText "tmux-${pkgs.lib.toLower module.type}.json" (
      builtins.toJSON {
        logo.type = "none";
        display = {
          pipe = true;
          showErrors = true;
          key.type = "none";
          percent = {
            type = 1;
            ndigits = 0;
            width = 3;
          };
        };
        modules = [ module ];
      }
    );
  networkTrafficConfig = usageConfig {
    type = "NetIO";
    format = "{rx-bytes} {tx-bytes}";
    defaultRouteOnly = true;
    waitTime = 1000;
  };
  cpuUsageConfig = usageConfig {
    type = "CPUUsage";
    format = "{avg}";
    waitTime = 1000;
  };
  memoryUsageConfig = usageConfig {
    type = "Memory";
    format = "{percentage}";
  };
in
rec {
  inherit cpuUsageConfig memoryUsageConfig;

  networkTraffic = pkgs.writeShellApplication {
    name = "tmux-network-traffic";
    runtimeInputs = [
      fastfetch
      pkgs.gawk
    ];
    text = ''
      export LC_ALL=C
      if ! sample=$(fastfetch --config ${networkTrafficConfig}); then
        sample=
      fi
      awk '
        function rate(bytes, unit) {
          # Promote before rounding could make the value exceed its four cells.
          for (unit = 1; bytes >= 999.5; ++unit) bytes /= 1024
          return sprintf(unit > 1 && bytes < 9.95 ? "%.1f%s" : "%.0f%s",
                         bytes, substr("BKMGTPE", unit, 1))
        }
        NR == 1 && NF == 2 && $1 ~ /^[0-9]{1,20}$/ && $2 ~ /^[0-9]{1,20}$/ {
          rx = rate($1 + 0); tx = rate($2 + 0)
        }
        END { printf "↓%4s ↑%4s", NR == 1 && rx ? rx : "?", NR == 1 && tx ? tx : "?" }
      ' <<< "$sample"
    '';
  };

  gpuSampleDirectory = "smind-gpu-usage";
  gpuSampleFile = "/run/${gpuSampleDirectory}/peak";
  gpuSampleIntervalSeconds = 5;
  gpuProbeMaxKiB = 1024;
  gpuNvidiaSmiPaths = [ "/run/current-system/sw/bin/nvidia-smi" "/usr/bin/nvidia-smi" ];

  mkGpuUsage =
    { nvtop, nvidiaSmiPaths, sampleFile, drmDirectory }:
    pkgs.writeShellApplication {
      name = "tmux-gpu-usage";
      runtimeInputs = [
        pkgs.coreutils
        pkgs.gawk
        pkgs.jq
      ];
      text = ''
        export LC_ALL=C
        ${pkgs.lib.optionalString (sampleFile != null) ''
          read_cache() {
            local stamp cached
            stamp=$(stat -Lc %Y -- /dev/fd/0) || return 1
            (( stamp <= EPOCHSECONDS && EPOCHSECONDS - stamp <= ${toString (3 * gpuSampleIntervalSeconds)} )) || return 1
            # Success from read means a NUL delimiter, not a complete record at EOF.
            if IFS= read -r -d "" cached; then return 1; fi
            [[ $cached == *$'\n' ]] || return 1
            cached=''${cached%$'\n'}
            [[ $cached =~ ^[[:blank:]]*([0-9]{1,3})%$ ]] || return 1
            (( 10#''${BASH_REMATCH[1]} <= 100 )) || return 1
            printf '%4s' "''${BASH_REMATCH[1]}%"
          }
          if { read_cache < ${pkgs.lib.escapeShellArg sampleFile}; } 2>/dev/null; then
            exit 0
          fi
        ''}
        if ! scratch=$(mktemp -d 2>/dev/null); then
          printf '%4s' --
          exit 0
        fi
        trap 'rm -rf -- "$scratch"' EXIT
        probe() {
          # Use a new inode so a stalled probe cannot hold the pipe or write a later sample.
          rm -f -- "$scratch/probe" || return 1
          (
            ulimit -f ${toString gpuProbeMaxKiB} || exit 1
            exec timeout --kill-after=1s 2s "$@"
          ) > "$scratch/probe" 2>/dev/null &&
            (( $(stat -Lc %s -- "$scratch/probe") < ${toString (gpuProbeMaxKiB * 1024)} ))
        }
        sample_nvtop() {
          if probe ${pkgs.lib.getExe nvtop} --snapshot; then
            jq -rs '
              select(length == 1) | .[0] | arrays | .[] | objects | .gpu_util
              | strings | select(test("^[0-9]{1,3}%$")) | rtrimstr("%")
            ' "$scratch/probe" 2>/dev/null || true
          fi
        }
        sample_nvidia() {
          local nvidia_smi
          local -a paths=(${pkgs.lib.escapeShellArgs nvidiaSmiPaths})
          for nvidia_smi in "''${paths[@]}"; do
            [[ -x "$nvidia_smi" ]] || continue
            if probe "$nvidia_smi" --query-gpu=utilization.gpu --format=csv,noheader,nounits; then
              cat -- "$scratch/probe"
              printf '\n'
              return
            fi
          done
        }
        sample_amdgpu() {
          local sensor
          for sensor in ${pkgs.lib.escapeShellArg drmDirectory}/card[0-9]*/device/gpu_busy_percent; do
            [[ -f "$sensor" ]] || continue
            if probe cat -- "$sensor"; then
              cat -- "$scratch/probe"
              printf '\n'
            fi
          done
        }
        { sample_nvtop; sample_nvidia; sample_amdgpu; } | awk '
          NF == 1 && $1 ~ /^[0-9]{1,3}$/ && $1 <= 100 {
            value = $1 + 0
            if (!seen || value > peak) peak = value
            seen = 1
          }
          END { printf "%4s", seen ? sprintf("%d%%", peak) : "--" }
        '
      '';
    };

  mkGpuUsagePublisher = gpuUsage: pkgs.writeShellApplication {
    name = "publish-gpu-usage";
    runtimeInputs = [ pkgs.coreutils ];
    text = ''
      [[ $# == 1 ]] || exit 64
      umask 022
      while true; do
        # Keep process details inside the GPU probe; publish only one percentage.
        sample=$(${pkgs.lib.getExe gpuUsage})
        if [[ $sample =~ ^[[:blank:]]*([0-9]{1,3})%$ ]] && (( 10#''${BASH_REMATCH[1]} <= 100 )); then
          printf '%s\n' "$sample" > "$1.new"
          mv -fT -- "$1.new" "$1"
        else
          rm -f -- "$1"
        fi
        sleep ${toString gpuSampleIntervalSeconds}
      done
    '';
  };

  mkStatusSampler =
    { gpuUsage, intervalSeconds }:
    pkgs.writeShellApplication {
      name = "tmux-status-sampler";
      runtimeInputs = [
        coreutils
        fastfetch
        pkgs.flock
        pkgs.tmux
      ];
      text = ''
        [[ $# == 2 && $2 =~ ^[0-9]+$ ]] || exit 64
        socket_path=$1
        expected_server_pid=$2
        [[ -S $socket_path ]] || exit 0

        server_matches() {
          local observed actual_server_pid actual_sampler
          observed=$(tmux -S "$socket_path" display-message -p '#{pid} #{@_smind_status_sampler}' 9>&-) || return 1
          actual_server_pid=''${observed%% *}
          actual_sampler=''${observed#* }
          [[ $actual_server_pid == "$expected_server_pid" && $actual_sampler == "$0" ]]
        }

        # Socket identity isolates server restarts; store identity permits generation handoff.
        socket_id=$(stat -Lc '%d-%i' -- "$socket_path") || exit 0
        sampler_store=''${0%/bin/*}
        sampler_id=''${sampler_store##*/}
        lock=$socket_path.$socket_id.$expected_server_pid.$sampler_id.sampler.lock
        # The kernel releases locks on every exit, including SIGKILL.
        exec 9>>"$lock"
        flock -n 9 || exit 0
        trap 'exit 0' HUP INT TERM

        # Children must not retain the lock descriptor if the sampler is killed.
        while server_matches; do
          cpu=$(fastfetch --config ${cpuUsageConfig} 9>&-) || cpu=
          memory=$(fastfetch --config ${memoryUsageConfig} 9>&-) || memory=
          [[ -n $cpu ]] || cpu='  --'
          [[ -n $memory ]] || memory='  --'
          network=$(${pkgs.lib.getExe networkTraffic} 9>&-)
          disk=$(${pkgs.lib.getExe diskSpace} 9>&-)
        ${pkgs.lib.optionalString (gpuUsage != null) ''
          gpu=$(${pkgs.lib.getExe gpuUsage} 9>&-) || gpu='  --'
        ''}

          server_matches || exit 0
          tmux -S "$socket_path" set-option -g @_smind_cpu_usage "$cpu" 9>&-
          tmux -S "$socket_path" set-option -g @_smind_memory_usage "$memory" 9>&-
          tmux -S "$socket_path" set-option -g @_smind_network_traffic "$network" 9>&-
          tmux -S "$socket_path" set-option -g @_smind_disk_space "$disk" 9>&-
        ${pkgs.lib.optionalString (gpuUsage != null) ''
          tmux -S "$socket_path" set-option -g @_smind_gpu_usage "$gpu" 9>&-
        ''}
          sleep ${toString intervalSeconds} 9>&-
        done
      '';
    };

  diskSpace = pkgs.writeShellApplication {
    name = "tmux-disk-space";
    runtimeInputs = [
      coreutils
      pkgs.gawk
    ];
    text = ''
      export LC_ALL=C
      available_gib() {
        local blocks
        if blocks=$(stat -Lfc '%a %S' -- "$1"); then
          awk '
            NF != 2 || $1 !~ /^-?[0-9]+$/ || $2 !~ /^[0-9]+$/ || $2 == 0 { print "?"; exit }
            {
              gib = $1 * $2 / (1024 ^ 3)
              if (gib <= 0) print "0G"
              else if (gib < 0.1) print "<0.1G"
              else if (gib < 10) printf "%.1fG", int(gib * 10) / 10
              else if (gib < 100000) printf "%.0fG", int(gib)
              else {
                # Keep the unit in GiB even for volumes that need a multiplier.
                gib /= 1000
                for (unit = 1; gib >= 10000; ++unit) gib /= 1000
                printf "%.0f%sG", int(gib), substr("kMGTPEZYRQ", unit, 1)
              }
            }
          ' <<< "$blocks"
        else
          printf '?'
        fi
      }

      if root=$(stat -Lc '%d' -- /) &&
         [[ $(stat -Lc '%d' -- "$HOME") == "$root" && $(stat -Lc '%d' -- /tmp) == "$root" ]]; then
        printf '/ %6s' "$(available_gib /)"
      else
        printf '~ %6s /tmp %6s' "$(available_gib "$HOME")" "$(available_gib /tmp)"
      fi
    '';
  };
}
