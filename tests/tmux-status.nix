{ pkgs }:

let
  lib = pkgs.lib;
  fakeFastfetch = pkgs.writeShellScriptBin "fastfetch" ''
    [[ $# == 2 && $1 == --config && -r $2 ]] || exit 64
    printf '%s\n' "$NET_SAMPLE"
    exit "$NET_EXIT"
  '';
  fakeStat = pkgs.writeShellScriptBin "stat" ''
    [[ $# == 4 && $3 == -- ]] || exit 64
    case "$4" in
      /) device=1; blocks='30932992 4096' ;;
      /tmp) device=$TMP_DEVICE; blocks=$TMP_BLOCKS ;;
      "$HOME") device=$HOME_DEVICE; blocks=$HOME_BLOCKS ;;
      *) exit 64 ;;
    esac
    case "$1 $2" in
      '-Lc %d') value=$device ;;
      '-Lfc %a %S') value=$blocks ;;
      *) exit 64 ;;
    esac
    [[ -n "$value" ]] || exit 1
    printf '%s\n' "$value"
  '';
  nvidiaSmi = pkgs.writeShellScriptBin "nvidia-smi" ''
    [[ $# == 2 && $1 == --query-gpu=utilization.gpu && $2 == --format=csv,noheader,nounits ]] || exit 64
    if [[ $GPU_HANG == 1 ]]; then
      trap "" TERM
      ${lib.getExe' pkgs.coreutils "sleep"} 6
    fi
    printf '%s\n' "$GPU_SAMPLE"
    exit "$GPU_EXIT"
  '';
  nvtop = pkgs.writeShellScriptBin "chosen-nvtop" ''
    [[ $# == 0 ]] || exit 64
    printf '%s' 'selected NVTOP'
  '';
  sudo = pkgs.writeShellScriptBin "sudo" ''
    [[ $# == 5 && $1 == -H && $2 == -u && $3 == root && $4 == -- ]] || exit 64
    [[ $SUDO_DENIED == 0 ]] || exit 1
    exec "$5"
  '';
  notExecutable = toString (pkgs.writeText "not-executable" "");
  nvtopView = import ../lib/tmux-nvtop.nix {
    inherit pkgs;
    package = nvtop;
    sudoPaths = [
      notExecutable
      (lib.getExe sudo)
    ];
  };
  fixtures = import ../lib/tmux-status.nix {
    inherit pkgs;
    fastfetch = fakeFastfetch;
    coreutils = fakeStat;
  };
  real = import ../lib/tmux-status.nix {
    inherit pkgs;
    fastfetch = fakeFastfetch;
    inherit (pkgs) coreutils;
  };
in
pkgs.runCommand "tmux-status" { } ''
  expect() {
    local expected=$1 actual
    shift
    actual=$("$@")
    if [[ "$actual" != "$expected" ]]; then
      printf 'Expected %q, got %q\n' "$expected" "$actual" >&2
      exit 1
    fi
  }

  network=${lib.getExe fixtures.networkTraffic}
  export NET_EXIT=0
  NET_SAMPLE='0 999' expect '↓  0B ↑999B' "$network"
  NET_SAMPLE='1000 12288' expect '↓1.0K ↑ 12K' "$network"
  NET_SAMPLE='348160 1023488' expect '↓340K ↑1.0M' "$network"
  NET_SAMPLE='10188 10189' expect '↓9.9K ↑ 10K' "$network"
  NET_SAMPLE='1288490189 18446744073709551615' expect '↓1.2G ↑ 16E' "$network"
  NET_SAMPLE='No default route' expect '↓   ? ↑   ?' "$network"
  NET_SAMPLE=$'0 0\n1 1' expect '↓   ? ↑   ?' "$network"
  NET_SAMPLE='0 0' NET_EXIT=1 expect '↓   ? ↑   ?' "$network"

  gpu=${
    lib.getExe (
      fixtures.mkGpuUsage [
        notExecutable
        (lib.getExe nvidiaSmi)
      ]
    )
  }
  export GPU_EXIT=0 GPU_HANG=0
  GPU_SAMPLE=$' 72\n0\nN/A\n42\n101\n100 4' expect ' 72%' "$gpu"
  GPU_SAMPLE=$'2\n100' expect '100%' "$gpu"
  GPU_SAMPLE=0 expect '  0%' "$gpu"
  GPU_SAMPLE=$'N/A\n1000\n-1\n1.5\n40%' expect '  --' "$gpu"
  GPU_SAMPLE=99 GPU_EXIT=1 expect '  --' "$gpu"
  GPU_SAMPLE=99 GPU_HANG=1 expect '  --' "$gpu"
  expect '  --' ${lib.getExe (fixtures.mkGpuUsage [ notExecutable ])}

  viewer=${lib.getExe nvtopView}
  SUDO_DENIED=0 expect 'selected NVTOP' "$viewer"
  status=0
  denied=$(SUDO_DENIED=1 "$viewer" </dev/null 2>&1) || status=$?
  [[ $status == 1 && "$denied" == *'NVTOP via sudo failed (exit 1).'* && "$denied" != *'selected NVTOP'* ]]

  disk=${lib.getExe fixtures.diskSpace}
  export HOME='/fixture home' HOME_BLOCKS='30932992 4096' TMP_BLOCKS='1992295 4096'
  HOME_DEVICE=1 TMP_DEVICE=1 expect '/   118G' "$disk"
  HOME_DEVICE=1 TMP_DEVICE=2 expect '~   118G /tmp   7.6G' "$disk"
  HOME_DEVICE=2 TMP_DEVICE=1 expect '~   118G /tmp   7.6G' "$disk"
  HOME_DEVICE=2 TMP_DEVICE=2 expect '~   118G /tmp   7.6G' "$disk"
  HOME_DEVICE=2 TMP_DEVICE=3 HOME_BLOCKS='0 4096' TMP_BLOCKS='1 4096' \
    expect '~     0G /tmp  <0.1G' "$disk"
  HOME_DEVICE=2 TMP_DEVICE=3 HOME_BLOCKS='209717297152 512' TMP_BLOCKS='-1 4096' \
    expect '~  100kG /tmp     0G' "$disk"
  HOME_DEVICE= TMP_DEVICE=1 HOME_BLOCKS= expect '~      ? /tmp   7.6G' "$disk"

  # Exercise the GNU stat adapter too, without assuming the runner's mount layout.
  export HOME="$TMPDIR/test home"
  mkdir "$HOME"
  stat=${lib.getExe' pkgs.coreutils "stat"}
  live=$(${lib.getExe real.diskSpace})
  root=$("$stat" -Lc '%d' -- /)
  if [[ $("$stat" -Lc '%d' -- "$HOME") == "$root" && $("$stat" -Lc '%d' -- /tmp) == "$root" ]]; then
    [[ "$live" == '/ '?????G ]]
  else
    [[ "$live" == '~ '?????G' /tmp '?????G ]]
  fi
  touch "$out"
''
