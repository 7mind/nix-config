# Supplies host-only facts that the portable harness module cannot access.
# The legacy cq wrapper (inputs.cq.homeManagerModules.dev-llm) is removed;
# cq4 is not wired yet. The harness itself comes from ponygirls.
{ config, lib, pkgs, inputs, ... }:
let
  cfg = config.smind.hm.dev.llm;
  host = config.smind.hm.globals;
  yoloScratch = "${config.xdg.cacheHome}/yolo-scratch";

  gpu = {
    nvidia = host.hw.nvidia.enable;
    amd = host.hw.amd.gpu.enable;
    intel = host.hw.intel.gpu.enable;
  };
  gpuEnabled = gpu.nvidia || gpu.amd || gpu.intel;

in
{
  imports = [ inputs.ponygirls.homeManagerModules.dev-llm ];

  config = lib.mkIf cfg.enable {
    smind.hm.dev.llm.extraSkills = {
      flurry = builtins.readFile ./skills/flurry/SKILL.md;
    } // lib.optionalAttrs cfg.yolo.vm.enable {
      local-test-vms = builtins.readFile ./skills/local-test-vms/SKILL.md;
    };

    # Register the codegraph MCP tools directly in Pi instead of behind
    # pi-mcp-adapter's mcp() proxy, so its tools load eagerly into context.
    # Scoped to this server (not `true`) so a future verbose MCP server stays
    # proxied. The legacy cq `ledger` server is not registered until cq4.
    smind.hm.dev.llm.pi.mcpDirectTools = [ "codegraph" ]; # "ledger"

    # Suppress Codex's "switch to a lower tier model" nudge on the rate-limit
    # (low-token) basis — "Approaching rate limits / uses fewer credits for
    # upcoming turns". Same preference the nudge's own "Keep current model
    # (never show again)" writes. The slow-response variant ("Giving this
    # request a little extra thought / retry with a faster model", prompt id
    # `safety-buffering-prompt`) has no suppression switch in codex 0.159.2;
    # its display is server-driven (x-codex-safety-buffering-* headers).
    programs.codex.settings.notice.hide_rate_limit_model_nudge = true;

    # Pin the Pi default model (matches the ponygirls module default; pinned
    # here so an upstream default change cannot drift it silently).
    smind.hm.dev.llm.models.pi.model = "mimo-v2.6-pro";

    # Fully permissive subagents policy. Setting any subagents* option makes
    # home-manager own ~/.pi/agent/subagents-policy.json as a complete file
    # (read-only store symlink), so no hand-maintained keys are lost.
    # subagentsRepos stays empty: only `sandbox` isolation needs registered
    # repos; worktree/none need nothing.
    smind.hm.dev.llm.pi.subagentsAllowAllModels = true; # any worker or gate-reviewer model
    smind.hm.dev.llm.pi.subagentsMaxDepth = 2; # deepest tree the extension supports
    smind.hm.dev.llm.pi.subagentsNesting = true; # children may delegate further
    smind.hm.dev.llm.pi.subagentsGateBypassAllowed = true; # governor may bypass gates
    smind.hm.dev.llm.pi.subagentsGateMaxRoundsCeiling = null; # unlimited agreement rounds
    # Runnable slots are shared by the whole tree (nested children and
    # reviewers too); each runnable agent is a full pi worker process, so host
    # CPU/RAM and provider rate limits are the real ceiling. Resident workers
    # must be >= runnable (asserted by the ponygirls module).
    smind.hm.dev.llm.pi.subagentsMaxRunnable = 8;
    smind.hm.dev.llm.pi.subagentsMaxResidentWorkers = 12;
    # smind.hm.dev.llm.pi.subagentsRepos = [
    #   { repoId = "ponygirls"; checkoutPath = "/home/pavel/work/safe/flakes/ponygirls"; allowWriters = true; }
    # ];

    home.activation.removeObsoleteClaudePluginBackup = lib.hm.dag.entryAfter [ "linkGeneration" ] ''
      backup=${lib.escapeShellArg "${config.programs.claude-code.configDir}/skills/claude-code-home-manager.hmbak"}
      manifest="$backup/.claude-plugin/plugin.json"
      if [ -f "$manifest" ] && ${pkgs.jq}/bin/jq -e '.name == "claude-code-home-manager"' "$manifest" >/dev/null; then
        rm -rf "$backup"
      fi
    '';

    home.activation.createYoloScratch = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
      run ${lib.getExe' pkgs.coreutils "mkdir"} -p -m 0700 -- ${lib.escapeShellArg yoloScratch}
    '';

    # GPU passthrough for the yolo sandbox, wired from this host's detected GPU
    # vendor(s) (cq no longer builds this in; the `--gpu`/`--no-gpu`/`--no-dev`
    # CLI flags are gone — GPU is bound statically whenever a vendor is present,
    # and `yolo --disable=gpu` (or `=amd`/`=nvidia`) drops the tagged binds AND
    # their prompt note for a run).
    #   - device nodes are `--dev-bind`'d, tagged "gpu" and (where specific) their vendor;
    #   - the non-device GPU userspace (/run/opengl-driver) and device
    #     enumeration tree (/sys) are ro-bound and untagged;
    #   - the availability notes are appended to both agents' system prompts.
    # /dev/dri is a directory, so it covers every render node (the old built-in
    # code iterated /dev/dri/*). Missing device paths are skipped at runtime.
    smind.hm.dev.llm.yolo.mounts = [
      {
        path = yoloScratch;
        access = "rw";
        instruction = "Use this per-user cache for temporary files that should survive sandbox sessions. Use a task-specific subdirectory; do not rely on caches for durable storage.";
      }
    ]
      ++ lib.optionals gpuEnabled [ { path = "/dev/dri"; access = "device"; tags = [ "gpu" ]; } ]
      ++ lib.optionals gpu.amd [ { path = "/dev/kfd"; access = "device"; tags = [ "gpu" "amd" ]; } ]
      ++ lib.optionals gpu.nvidia (map (path: { inherit path; access = "device"; tags = [ "gpu" "nvidia" ]; }) [
        "/dev/nvidiactl"
        "/dev/nvidia-modeset"
        "/dev/nvidia-uvm"
        "/dev/nvidia-uvm-tools"
        "/dev/nvidia0"
        "/dev/nvidia-caps"
      ])
      ++ lib.optionals gpuEnabled [
        { path = "/run/opengl-driver"; access = "ro"; }
        { path = "/sys"; access = "ro"; }
      ];

    # GPU availability notes (replace cq's deleted built-in note); appended
    # after the module's YOLO/SSH/GitHub notes. target "*" → Claude and Pi.
    # One generic (vendor-neutral) note plus one note per detected vendor — a
    # host with both NVIDIA and AMD (e.g. nvidia+rocm) gets both vendor notes.
    # Each carries the "gpu" tag (vendor notes also the vendor tag) so
    # `yolo --disable=gpu` (or `=amd`/`=nvidia`) hides the note with its devices.
    smind.hm.dev.llm.yolo.promptExtensions = [
      {
        prompt = "GPU access is enabled inside this sandbox. /dev/dri, /sys, and /run/opengl-driver are bound — you can run GPU-accelerated workloads (llama.cpp, Vulkan, OpenCL) directly without leaving the sandbox; see the vendor-specific note for the native compute stack.";
        target = "*";
        tags = [ "gpu" ];
        when = gpuEnabled;
      }
      {
        prompt = "NVIDIA GPU present: the /dev/nvidia* device nodes are bound — run CUDA workloads (and the llama.cpp CUDA backend) directly.";
        target = "*";
        tags = [ "gpu" "nvidia" ];
        when = gpu.nvidia;
      }
      {
        prompt = "AMD GPU present: /dev/kfd is bound — run ROCm/HIP workloads (and the llama.cpp ROCm/HIP backend) directly.";
        target = "*";
        tags = [ "gpu" "amd" ];
        when = gpu.amd;
      }
      {
        prompt = "Intel GPU present: the render nodes under /dev/dri are bound — run SYCL / oneAPI Level-Zero workloads (and the llama.cpp SYCL backend) directly.";
        target = "*";
        tags = [ "gpu" "intel" ];
        when = gpu.intel;
      }
    ];
  };
}
