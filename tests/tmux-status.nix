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
    printf '%s' "$GPU_SAMPLE"
    exit "$GPU_EXIT"
  '';
  nvtopSnapshot = pkgs.writeShellScriptBin "nvtop" ''
    [[ $# == 1 && $1 == --snapshot ]] || exit 64
    if [[ $NVTOP_FLOOD == 1 ]]; then
      ${lib.getExe' pkgs.coreutils "head"} -c 2097152 /dev/zero || exit 1
    fi
    printf '%s\n' "$NVTOP_SAMPLE"
    exit "$NVTOP_EXIT"
  '';
  nvtop = pkgs.writeShellScriptBin "chosen-nvtop" ''
    if [[ $# != 0 ]]; then
      [[ $# == 2 && $1 == --config-file && $2 == /root/.config/nvtop/interface.ini && $HOME == /root && ! -v XDG_CONFIG_HOME ]] || exit 64
    fi
    printf '%s' 'selected NVTOP'
  '';
  nvtopAdmin = (import ../lib/tmux-nvtop-admin.nix { pkgs = pkgs // { inherit nvtop; }; }).package;
  sudo = pkgs.writeShellScriptBin "sudo" ''
    if [[ $EXPECT_NONINTERACTIVE == 1 ]]; then
      [[ $1 == -n ]] || exit 64
      shift
    fi
    [[ $# == 5 && $1 == -H && $2 == -u && $3 == root && $4 == -- && $5 == "$EXPECTED_SUDO_TARGET" ]] || exit 64
    [[ $SUDO_DENIED == 0 ]] || exit 1
    exec "$5"
  '';
  notExecutable = toString (pkgs.writeText "not-executable" "");
  nvtopView = hostAdminPath: import ../lib/tmux-nvtop.nix {
    inherit pkgs hostAdminPath;
    package = nvtop;
    sudoPaths = [ notExecutable (lib.getExe sudo) ];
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
  samplerFastfetch = pkgs.writeShellScriptBin "fastfetch" ''
    [[ $# == 2 && $1 == --config ]] || exit 64
    case "$2" in
      *tmux-cpuusage.json) key=cpu; sample=' 17%' ;;
      *tmux-memory.json) key=memory; sample=' 28%' ;;
      *tmux-netio.json) key=network; sample='0 999' ;;
      *) exit 64 ;;
    esac
    printf '%s\n' "$key" >> "$PROBE_LOG"
    printf '%s\n' "$sample"
  '';
  samplerGpu = pkgs.writeShellScriptBin "sampler-gpu" ''
    printf 'gpu\n' >> "$PROBE_LOG"
    printf ' 43%%'
  '';
  samplerHelpers = import ../lib/tmux-status.nix {
    inherit pkgs;
    fastfetch = samplerFastfetch;
    inherit (pkgs) coreutils;
  };
  sampler = samplerHelpers.mkStatusSampler {
    gpuUsage = samplerGpu;
    intervalSeconds = 1;
  };
  samplerNext = sampler.overrideAttrs (_: {
    name = "tmux-status-sampler-next";
  });
  gpuProbe = sampleFile: fixtures.mkGpuUsage {
    nvtop = nvtopSnapshot;
    nvidiaSmiPaths = [ notExecutable (lib.getExe nvidiaSmi) ];
    inherit sampleFile;
    drmDirectory = "./drm";
  };
  gpuPublisher = fixtures.mkGpuUsagePublisher (gpuProbe null);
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

  gpu=${lib.getExe (gpuProbe null)}
  export GPU_EXIT=0 GPU_HANG=0 NVTOP_EXIT=0 NVTOP_SAMPLE='[]' GPU_SAMPLE='N/A'
  GPU_SAMPLE=$' 72\n0\nN/A\n42\n101\n100 4' expect ' 72%' "$gpu"
  GPU_SAMPLE=$'2\n100' expect '100%' "$gpu"
  GPU_SAMPLE=0 expect '  0%' "$gpu"
  GPU_SAMPLE=$'N/A\n1000\n-1\n1.5\n40%' expect '  --' "$gpu"
  GPU_SAMPLE=99 GPU_EXIT=1 expect '  --' "$gpu"
  GPU_SAMPLE=99 GPU_HANG=1 expect '  --' "$gpu"
  expect '  --' ${lib.getExe (fixtures.mkGpuUsage { nvtop = nvtopSnapshot; nvidiaSmiPaths = [ notExecutable ]; sampleFile = null; drmDirectory = "./drm"; })}
  NVTOP_SAMPLE='[{"device_name":"Intel Arc","gpu_util":"37%"},{"device_name":"AMD Radeon","gpu_util":"58%"},{"gpu_util":null}]' GPU_SAMPLE=23 expect ' 58%' "$gpu"
  NVTOP_SAMPLE='[{"device_name":"AMD Radeon","gpu_util":"58%"}]' GPU_SAMPLE=87 expect ' 87%' "$gpu"
  NVTOP_SAMPLE='[{"gpu_util":"0%"}]' expect '  0%' "$gpu"
  NVTOP_SAMPLE='[{"gpu_util":"41%"},{"gpu_util":"120%"}]' GPU_SAMPLE=99 GPU_EXIT=1 expect ' 41%' "$gpu"
  NVTOP_SAMPLE='not JSON' GPU_SAMPLE=33 expect ' 33%' "$gpu"
  NVTOP_SAMPLE='[{"gpu_util":"97%"}]' NVTOP_EXIT=1 GPU_SAMPLE=33 expect ' 33%' "$gpu"
  NVTOP_FLOOD=1 GPU_SAMPLE=34 expect ' 34%' "$gpu"
  mkdir -p drm/card0/device drm/card2/device
  printf '%s\n' 62 > drm/card0/device/gpu_busy_percent
  printf '%s\n' 103 > drm/card2/device/gpu_busy_percent
  expect ' 62%' "$gpu"
  GPU_SAMPLE=71 NVTOP_SAMPLE='[{"gpu_util":"81%"}]' expect ' 81%' "$gpu"
  GPU_SAMPLE=87 expect ' 87%' "$gpu"
  TMPDIR="$PWD/missing-temp" expect '  --' "$gpu"
  rm -r drm

  cached_gpu=${lib.getExe (gpuProbe "./gpu-sample")}
  (
    NVTOP_SAMPLE='[{"gpu_util":"86%","processes":[{"command":"do not publish"}]}]' \
      ${lib.getExe gpuPublisher} ./gpu-sample &
    publisher=$!
    trap 'kill "$publisher" 2>/dev/null || true; wait "$publisher" 2>/dev/null || true' EXIT
    for _ in {1..50}; do
      [[ -f ./gpu-sample ]] && break
      sleep 0.1
    done
    expect ' 86%' "$cached_gpu"
    [[ $(<./gpu-sample) == ' 86%' ]]
  )
  touch -d @1 ./gpu-sample
  NVTOP_SAMPLE='[{"gpu_util":"21%"}]' expect ' 21%' "$cached_gpu"
  printf '%s\n' '--' > ./gpu-sample
  GPU_SAMPLE=33 expect ' 33%' "$cached_gpu"
  printf '%s\n' '235%' > ./gpu-sample
  GPU_SAMPLE=47 expect ' 47%' "$cached_gpu"
  printf '%s\n' ' 86%' 'extra record' > ./gpu-sample
  GPU_SAMPLE=48 expect ' 48%' "$cached_gpu"
  printf ' 86%%\0\n' > ./gpu-sample
  GPU_SAMPLE=49 expect ' 49%' "$cached_gpu"
  (
    ${lib.getExe gpuPublisher} ./gpu-sample &
    publisher=$!
    trap 'kill "$publisher" 2>/dev/null || true; wait "$publisher" 2>/dev/null || true' EXIT
    for _ in {1..50}; do
      [[ ! -e ./gpu-sample ]] && break
      sleep 0.1
    done
    [[ ! -e ./gpu-sample ]]
  )

  viewer=${lib.getExe (nvtopView notExecutable)}
  EXPECTED_SUDO_TARGET=${lib.getExe nvtop} SUDO_DENIED=0 expect 'selected NVTOP' "$viewer"
  viewer_admin=${lib.getExe (nvtopView (lib.getExe nvtopAdmin))}
  export EXPECTED_SUDO_TARGET=${lib.getExe nvtopAdmin}
  XDG_CONFIG_HOME="$PWD" SUDO_DENIED=0 EXPECT_NONINTERACTIVE=1 expect 'selected NVTOP' "$viewer_admin"
  status=0
  denied=$(SUDO_DENIED=1 EXPECT_NONINTERACTIVE=1 "$viewer_admin" </dev/null 2>&1) || status=$?
  [[ $status == 1 && "$denied" == *'NVTOP via sudo failed (exit 1).'* && "$denied" != *'selected NVTOP'* ]]
  status=0
  ${lib.getExe nvtopAdmin} --config-file arbitrary || status=$?
  [[ $status == 64 ]]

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

  # A single sampler publishes dummy probe readings through a real tmux server.
  export LC_ALL=C.UTF-8
  export TMUX_TMPDIR="$TMPDIR/tmux-sockets"
  mkdir -p "$TMUX_TMPDIR"
  unset TMUX TMUX_PANE
  tmux=${lib.getExe pkgs.tmux}
  socket=$TMUX_TMPDIR/sampler.sock
  export PROBE_LOG="$TMPDIR/probes.log"
  : > "$PROBE_LOG"
  "$tmux" -S "$socket" new-session -d -s sampler -x 120 -y 12 sleep 60
  server_pid=$("$tmux" -S "$socket" display-message -p '#{pid}')
  sampler_pid=
  orphan_pid=
  cleanup_sampler() {
    if [[ -n $orphan_pid ]]; then
      kill -CONT "$orphan_pid" 2>/dev/null || true
      kill -TERM "$orphan_pid" 2>/dev/null || true
      wait "$orphan_pid" 2>/dev/null || true
    fi
    if [[ -n $sampler_pid ]]; then
      kill -CONT "$sampler_pid" 2>/dev/null || true
      kill -TERM "$sampler_pid" 2>/dev/null || true
      wait "$sampler_pid" 2>/dev/null || true
    fi
    "$tmux" -S "$socket" kill-server 2>/dev/null || true
  }
  trap cleanup_sampler EXIT
  expect_locks_released() {
    local candidate
    for candidate in "$socket".*.sampler.lock; do
      [[ -f $candidate ]] || continue
      if ! ${lib.getExe pkgs.flock} -n "$candidate" true; then
        printf 'Sampler lock remained held: %s\n' "$candidate" >&2
        exit 1
      fi
    done
  }
  wait_for_probes_above() {
    local baseline=$1 count
    for _ in {1..50}; do
      count=$(wc -l < "$PROBE_LOG")
      if (( count > baseline )); then
        return 0
      fi
      sleep 0.1
    done
    printf 'Probe count did not increase: before=%s after=%s\n' "$baseline" "$count" >&2
    return 1
  }
  "$tmux" -S "$socket" set-option -g @_smind_status_sampler ${lib.getExe sampler}
  ${lib.getExe sampler} "$socket" "$server_pid" &
  sampler_pid=$!
  found=0
  for _ in {1..50}; do
    cpu=$("$tmux" -S "$socket" show-options -gqv @_smind_cpu_usage)
    memory=$("$tmux" -S "$socket" show-options -gqv @_smind_memory_usage)
    network_sample=$("$tmux" -S "$socket" show-options -gqv @_smind_network_traffic)
    gpu_sample=$("$tmux" -S "$socket" show-options -gqv @_smind_gpu_usage)
    if [[ $cpu == ' 17%' && $memory == ' 28%' &&
          $network_sample == '↓  0B ↑999B' && $gpu_sample == ' 43%' ]]; then
      found=1
      break
    fi
    sleep 0.1
  done
  if [[ $found != 1 ]]; then
    printf 'Sampler values: cpu=%q memory=%q network=%q gpu=%q\n' \
      "$cpu" "$memory" "$network_sample" "$gpu_sample" >&2
    exit 1
  fi

  kill -STOP "$sampler_pid"
  sleep 0.2
  probes_before=$(wc -l < "$PROBE_LOG")
  ${lib.getExe sampler} "$socket" "$server_pid"
  probes_after=$(wc -l < "$PROBE_LOG")
  if [[ $probes_before != "$probes_after" ]]; then
    printf 'Second sampler added probes: before=%s after=%s\n' "$probes_before" "$probes_after" >&2
    exit 1
  fi
  "$tmux" -S "$socket" set-option -g @_smind_status_sampler ${lib.getExe samplerNext}
  ${lib.getExe samplerNext} "$socket" "$server_pid" &
  successor_pid=$!
  kill -CONT "$sampler_pid"
  wait "$sampler_pid"
  sampler_pid=$successor_pid
  wait_for_probes_above "$probes_after"
  kill -TERM "$sampler_pid"
  wait "$sampler_pid"
  sampler_pid=
  expect_locks_released

  probes_before=$(wc -l < "$PROBE_LOG")
  ${lib.getExe samplerNext} "$socket" "$server_pid" &
  sampler_pid=$!
  wait_for_probes_above "$probes_before"
  kill -KILL "$sampler_pid"
  wait "$sampler_pid" 2>/dev/null || true
  sampler_pid=
  remaining_locks=("$socket".*.sampler.lock)
  if [[ ! -f ''${remaining_locks[0]} ]]; then
    printf 'SIGKILL left no sampler lockfile to reuse\n' >&2
    exit 1
  fi

  probes_before=$(wc -l < "$PROBE_LOG")
  ${lib.getExe samplerNext} "$socket" "$server_pid" &
  sampler_pid=$!
  wait_for_probes_above "$probes_before"
  kill -TERM "$sampler_pid"
  wait "$sampler_pid"
  sampler_pid=
  expect_locks_released

  # A crashed server's orphan must not block the next server on the same socket path.
  probes_before=$(wc -l < "$PROBE_LOG")
  ${lib.getExe samplerNext} "$socket" "$server_pid" &
  sampler_pid=$!
  wait_for_probes_above "$probes_before"
  orphan_pid=$sampler_pid
  sampler_pid=
  kill -KILL "$server_pid"
  "$tmux" -S "$socket" new-session -d -s restarted -x 120 -y 12 sleep 60
  server_pid=$("$tmux" -S "$socket" display-message -p '#{pid}')
  "$tmux" -S "$socket" set-option -g @_smind_status_sampler ${lib.getExe samplerNext}
  probes_before=$(wc -l < "$PROBE_LOG")
  ${lib.getExe samplerNext} "$socket" "$server_pid" &
  sampler_pid=$!
  wait_for_probes_above "$probes_before"
  wait "$orphan_pid"
  orphan_pid=
  kill -TERM "$sampler_pid"
  wait "$sampler_pid"
  sampler_pid=
  expect_locks_released
  "$tmux" -S "$socket" kill-server

  touch "$out"
''
