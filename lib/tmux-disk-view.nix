{
  pkgs,
  dysk,
  util-linux,
  zfsDevice,
}:

let
  inherit (pkgs.stdenv.hostPlatform) isLinux;
in
pkgs.writeShellApplication {
  name = "tmux-disk-view";
  runtimeInputs = [
    dysk
    pkgs.jq
    pkgs.less
  ]
  ++ pkgs.lib.optional isLinux util-linux;
  text = ''
    zfs_usage() {
      local mounts=$1 zfs pools status
      if [[ ! -e ${pkgs.lib.escapeShellArg zfsDevice} ]]; then
        status='/dev/zfs is unavailable'
      elif ! zfs=$(PATH="$PATH:/run/current-system/sw/bin:/usr/sbin:/sbin" type -P zfs); then
        status='zfs executable not found'
      elif ! pools=$(LC_ALL=C "$zfs" list -d 0 -t filesystem -o name,used,avail 2>&1); then
        printf '\nZFS pool usage unavailable: %s\n' "$pools"
        return
      elif [[ -n "$pools" && "$pools" != 'no datasets available' ]]; then
        printf '\nZFS pools (available at the pool root; dataset limits may differ)\n%s\n' "$pools"
        return
      else
        status='no pool roots visible'
      fi

      if jq -e 'any(.[]; .["fs-type"] == "zfs")' <<< "$mounts" >/dev/null; then
        printf '\nZFS pool usage unavailable: %s\n' "$status"
      fi
    }

    report() {
      local color=$1 mounts filter='type <> zfs & remote = no'
      printf 'Disk space  ·  q closes this view\n\nLocal filesystems\n'
      if ! mounts=$(dysk --remote-stats no --filter 'remote = no' --json) ||
         ! jq -e 'type == "array"' <<< "$mounts" >/dev/null; then
        printf 'Dysk could not read local filesystems.\n' >&2
        return 1
      fi
      ${pkgs.lib.optionalString isLinux ''
        if jq -e 'any(.[]; .["fs-type"] == "btrfs")' <<< "$mounts" >/dev/null; then
          local excluded
          # Choose only between rows Dysk will show, so a hidden bind cannot win.
          if excluded=$({ printf '%s\n' "$mounts"; findmnt --kernel --list --json --output ID,UUID; } |
            jq -ser '
              (.[1].filesystems | map(select(.uuid != null) |
                {key: (.id | tostring), value: .uuid}) | from_entries) as $uuids
              | .[0] | map(select(.["fs-type"] == "btrfs"))
              | group_by($uuids[(.id | tostring)] // .fs)
              | map(sort_by(.["mount-point"] | [length, .])[1:][] | "id <> \(.id)")
              | join(" & ")
            '); then
            if [[ -n "$excluded" ]]; then
              filter+=" & (type <> btrfs | ($excluded))"
            fi
          else
            printf 'Could not group Btrfs subvolumes; showing mounted rows.\n'
          fi
        fi
      ''}
      if jq -e 'any(.[]; .["fs-type"] != "zfs")' <<< "$mounts" >/dev/null; then
        dysk --remote-stats no --filter "$filter" --color "$color" --units binary \
          --cols mp+type+disk+used+use+free+size --sort mp
      else
        printf 'No non-ZFS filesystems to show.\n'
      fi
      zfs_usage "$mounts"
    }

    if [[ -t 1 ]]; then
      report yes 2>&1 | LESS="" LESSHISTFILE=- LESSSECURE=1 less -RS
    else
      report no
    fi
  '';
}
