{ pkgs }:

let
  inherit (pkgs.stdenv.hostPlatform) isLinux;
  dysk = pkgs.writeShellScriptBin "dysk" ''
    [[ $1 == --remote-stats && $2 == no && $3 == --filter ]] || exit 64
    if [[ $5 == --json ]]; then
      [[ $4 == 'remote = no' ]] || exit 64
      printf '%s\n' "$DISK_MOUNTS"
    else
      printf 'Dysk filter: %s\n' "$4"
    fi
  '';
  findmnt = pkgs.writeShellScriptBin "findmnt" ''
    [[ $* == '--kernel --list --json --output ID,UUID' ]] || exit 64
    printf '%s\n' "$MOUNT_IDS"
  '';
  zfs = pkgs.writeShellScriptBin "zfs" ''
    [[ $* == 'list -d 0 -t filesystem -o name,used,avail' ]] || exit 64
    case "$ZFS_STATE" in
      ready) printf 'NAME     USED  AVAIL\nrpool    120G   900G\narchive  250G   900G\n' ;;
      empty) printf 'no datasets available\n' >&2 ;;
      denied) printf 'permission denied\n' >&2; exit 1 ;;
      *) exit 64 ;;
    esac
  '';
  mkView =
    zfsDevice:
    pkgs.callPackage ../lib/tmux-disk-view.nix {
      inherit dysk zfsDevice;
      util-linux = findmnt;
    };
  view = mkView (toString (pkgs.writeText "fake-zfs-device" ""));
  withoutDevice = mkView "/nonexistent-zfs-device-for-test";
  mount = type: id: fs: path: {
    inherit id fs;
    fs-type = type;
    mount-point = path;
  };
  regular = [ (mount "ext4" 10 "/dev/mapper/vg-data" "/data") ];
  btrfs = [
    (mount "btrfs" 21 "/dev/dm-1" "/home with spaces")
    (mount "btrfs" 20 "/dev/mapper/vg-root" "/")
    (mount "btrfs" 31 "/dev/nvme0n1p2" "/work/build")
    (mount "btrfs" 30 "/dev/nvme0n1p2" "/work")
  ];
  zfsMounts = [
    (mount "zfs" 40 "rpool/root" "/sysroot")
    (mount "zfs" 41 "rpool/home" "/home")
  ];
in
pkgs.runCommand "tmux-disk-view-check" { } ''
  export PATH=${pkgs.lib.makeBinPath [ zfs ]}:"$PATH"
  export MOUNT_IDS='{"filesystems":[{"id":20,"uuid":"root-id"},{"id":21,"uuid":"root-id"},{"id":22,"uuid":"root-id"},{"id":30,"uuid":null},{"id":31,"uuid":null}]}'
  view=${pkgs.lib.getExe view}
  base_filter='Dysk filter: type <> zfs & remote = no'

  contains() {
    if [[ "$result"$'\n' != *"$1"* ]]; then
      printf 'Missing %q in:\n%s\n' "$1" "$result" >&2
      exit 1
    fi
  }
  excludes() {
    if [[ "$result" == *"$1"* ]]; then
      printf 'Unexpected %q in:\n%s\n' "$1" "$result" >&2
      exit 1
    fi
  }

  result=$(DISK_MOUNTS='${builtins.toJSON regular}' ZFS_STATE=empty "$view")
  contains "$base_filter"$'\n'
  excludes 'ZFS pools ('
  excludes 'pool usage unavailable'

  result=$(DISK_MOUNTS='${builtins.toJSON (regular ++ zfsMounts)}' ZFS_STATE=ready "$view")
  contains "$base_filter"$'\n'
  contains 'rpool    120G   900G'
  contains 'archive  250G   900G'
  excludes 'rpool/home'

  ${pkgs.lib.optionalString isLinux ''
    result=$(DISK_MOUNTS='${builtins.toJSON (regular ++ btrfs)}' ZFS_STATE=empty "$view")
    contains "$base_filter & (type <> btrfs | ("
    contains 'id <> 21'
    contains 'id <> 31'
    excludes 'id <> 20'
    excludes 'id <> 22'
    excludes 'id <> 30'

    result=$(DISK_MOUNTS='${builtins.toJSON btrfs}' MOUNT_IDS='{}' ZFS_STATE=empty "$view" 2>&1)
    contains 'Could not group Btrfs subvolumes'
    contains "$base_filter"$'\n'
  ''}

  result=$(DISK_MOUNTS='${builtins.toJSON zfsMounts}' ZFS_STATE=denied "$view")
  contains 'No non-ZFS filesystems to show.'
  contains 'ZFS pool usage unavailable: permission denied'
  excludes 'Dysk filter:'

  result=$(DISK_MOUNTS='${builtins.toJSON zfsMounts}' ZFS_STATE=empty "$view")
  contains 'ZFS pool usage unavailable: no pool roots visible'

  result=$(DISK_MOUNTS='${builtins.toJSON zfsMounts}' ZFS_STATE=ready ${pkgs.lib.getExe withoutDevice})
  contains 'ZFS pool usage unavailable: /dev/zfs is unavailable'
  excludes 'rpool    120G   900G'

  touch "$out"
''
