{ pkgs }:

let
  helperDir = "/usr/local/libexec/smind-tmux-bandwhich";
  standaloneHelper = uid: "${helperDir}/${uid}/bandwhich";
  package = pkgs.bandwhich;
in
{
  inherit standaloneHelper;
  nixosWrapper = "/run/wrappers/bin/bandwhich";

  installer = pkgs.writeShellApplication {
    name = "install-tmux-bandwhich";
    inheritPath = false;
    runtimeInputs = [ pkgs.acl pkgs.coreutils pkgs.diffutils pkgs.libcap pkgs.nix pkgs.util-linux ];
    text = ''
      fail() {
        printf 'install-tmux-bandwhich: %s\n' "$1" >&2
        exit 1
      }

      [[ $# == 1 ]] || fail 'usage: install-tmux-bandwhich --check | LOGIN'
      if [[ $1 == --check ]]; then
        uid=$UID
      else
        [[ $EUID == 0 ]] || fail 'run this installer as root'
        uid=$(id -u -- "$1") || fail 'unknown login'
        [[ $uid != 0 ]] || fail 'select a non-root login'
      fi

      package=${package}
      source=${pkgs.lib.getExe package}
      account_dir=${helperDir}/$uid
      destination=${standaloneHelper "$uid"}
      pin=$account_dir/gc-''${package##*/}
      caps=cap_net_raw=ep
      if [[ $1 == --check ]]; then
        if [[ ! -L $destination && -x $destination && $(stat -c %u -- "$destination") == 0 &&
              $(getcap "$destination") == "$destination $caps" && $(readlink -- "$pin") == "$package" ]] &&
           cmp -s -- "$source" "$destination"; then
          exit 0
        fi
        exit 1
      fi

      trusted_directory() {
        local mode
        [[ -d $1 && ! -L $1 && -O $1 ]] || fail "untrusted directory: $1"
        mode=$(stat -c %a -- "$1")
        (( (8#$mode & 022) == 0 )) || fail "writable directory: $1"
      }

      for dir in / /usr /usr/local /nix /nix/var /nix/var/nix "$package" "$package/bin"; do
        trusted_directory "$dir"
      done
      [[ -d /nix/store && ! -L /nix/store && -O /nix/store ]] || fail 'a root-owned Nix store is required'
      store_mode=$(stat -c %a -- /nix/store)
      if (( (8#$store_mode & 002) != 0 || (8#$store_mode & 020) != 0 && (8#$store_mode & 01000) == 0 )); then
        fail 'unsafe Nix store permissions'
      fi
      [[ -f $source && ! -L $source && -O $source ]] || fail 'the Bandwhich executable must be owned by root'
      source_mode=$(stat -c %a -- "$source")
      (( (8#$source_mode & 022) == 0 )) || fail 'the Bandwhich executable is writable by other users'

      for dir in /usr/local/libexec ${helperDir}; do
        if [[ ! -e $dir && ! -L $dir ]]; then mkdir -m 0755 -- "$dir"; fi
        trusted_directory "$dir"
      done
      if [[ ! -e $account_dir && ! -L $account_dir ]]; then mkdir -m 0711 -- "$account_dir"; fi
      trusted_directory "$account_dir"
      [[ $(stat -c %a -- "$account_dir") == 711 ]] || fail "unexpected directory permissions: $account_dir"
      exec 9<"$account_dir"
      flock -n 9 || fail 'another installer is running for this login'
      gid=$(id -g -- "$1")
      setpriv --reuid "$uid" --regid "$gid" --init-groups --no-new-privs -- \
        ${pkgs.lib.getExe' pkgs.coreutils "test"} -x "$account_dir" || fail "login $1 cannot traverse $account_dir"
      mount_options=$(findmnt -rn -o OPTIONS --target "$account_dir")
      case ",$mount_options," in
        *,nosuid,*|*,noexec,*) fail "$account_dir must allow execution and file capabilities" ;;
      esac

      old_caps=
      if [[ -e $destination || -L $destination ]]; then
        [[ -f $destination && ! -L $destination && -O $destination ]] || fail "untrusted existing helper: $destination"
        old_caps=$(getcap "$destination")
        [[ -z $old_caps || $old_caps == "$destination $caps" ]] || fail "unexpected capabilities: $old_caps"
      fi

      # Register with Nix while it protects the ELF's runtime closure from GC.
      nix-store --store daemon --option substitute false --realise "$package" --add-root "$pin" >/dev/null

      stage=$(mktemp -d "$account_dir/.install.XXXXXXXX")
      trap 'rm -f -- "$stage/bandwhich"; rmdir -- "$stage"' EXIT
      install -o root -g root -m 0700 -- "$source" "$stage/bandwhich"
      setfacl -b -m "u:$uid:rx" -- "$stage/bandwhich"
      setcap "$caps" "$stage/bandwhich"
      setcap -v "$caps" "$stage/bandwhich" >/dev/null

      # An open file descriptor may outlive replacement of the path.
      if [[ -n $old_caps ]]; then setcap -r "$destination"; fi
      mv -fT -- "$stage/bandwhich" "$destination"
      printf 'Installed %s for %s (uid %s).\n' "$destination" "$1" "$uid"
    '';
  };
}
