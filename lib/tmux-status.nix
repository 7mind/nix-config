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
in
{
  cpuUsageConfig = usageConfig {
    type = "CPUUsage";
    format = "{avg}";
    waitTime = 1000;
  };
  memoryUsageConfig = usageConfig {
    type = "Memory";
    format = "{percentage}";
  };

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

  mkGpuUsage =
    nvidiaSmiPaths:
    pkgs.writeShellApplication {
      name = "tmux-gpu-usage";
      runtimeInputs = [
        pkgs.coreutils
        pkgs.gawk
      ];
      text = ''
        export LC_ALL=C
        sample=
        nvidia_smi_paths=(${pkgs.lib.escapeShellArgs nvidiaSmiPaths})
        for nvidia_smi in "''${nvidia_smi_paths[@]}"; do
          [[ -x "$nvidia_smi" ]] || continue
          if ! sample=$(timeout --kill-after=1s 2s "$nvidia_smi" \
            --query-gpu=utilization.gpu --format=csv,noheader,nounits) 2>/dev/null; then
            sample=
          fi
          break
        done
        awk '
          NF == 1 && $1 ~ /^[0-9]{1,3}$/ && $1 <= 100 {
            value = $1 + 0
            if (!seen || value > peak) peak = value
            seen = 1
          }
          END { printf "%4s", seen ? sprintf("%d%%", peak) : "--" }
        ' <<< "$sample"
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
