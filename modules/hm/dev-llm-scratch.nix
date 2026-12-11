{ config, lib, pkgs, ... }:
let
  cfg = config.smind.hm.dev.llm;
  directories = cfg.scratchDirectories;
  defaultPath = "${config.xdg.cacheHome}/yolo-scratch";
  renderDirectory = dir: "- `${dir.path}`" + lib.optionalString (dir.purpose != null) " — ${dir.purpose}";
in
{
  options.smind.hm.dev.llm.scratchDirectories = lib.mkOption {
    type = lib.types.listOf (lib.types.submodule {
      options = {
        path = lib.mkOption {
          type = lib.types.strMatching "/[^[:cntrl:]]+";
          description = "An absolute, normalized host directory exposed read-write at the same path in Yolo.";
        };
        purpose = lib.mkOption {
          type = lib.types.nullOr lib.types.singleLineStr;
          default = null;
          description = "Optional short guidance for agents using this scratch directory. Do not include secrets.";
        };
      };
    });
    default = [ ];
    example = [{ path = "/srv/agent-builds"; purpose = "Disposable build intermediates."; }];
    description = ''
      Shared scratch directories listed in the managed agent contexts and
      exposed read-write in Yolo. With LLM support enabled the per-user
      XDG cache's `yolo-scratch` directory is included and created on activation.
      Additional directories must be provisioned separately. No automatic
      cleanup is performed.
    '';
  };

  config = lib.mkIf cfg.enable {
    smind.hm.dev.llm.scratchDirectories = lib.mkBefore [
      { path = defaultPath; purpose = "Temporary files that should survive agent sessions."; }
    ];

    home.activation.createYoloScratch = lib.mkIf (lib.any (dir: dir.path == defaultPath) directories)
      (lib.hm.dag.entryAfter [ "writeBoundary" ] ''
        run ${lib.getExe' pkgs.coreutils "mkdir"} -p -m 0700 -- ${lib.escapeShellArg defaultPath}
      '');

    smind.hm.dev.llm.yolo.mounts = map (dir: {
      inherit (dir) path;
      access = "rw";
      instruction = "Shared scratch directory. Use a task-specific subdirectory; do not rely on scratch for durable storage."
        + lib.optionalString (dir.purpose != null) " ${dir.purpose}";
    }) directories;

    smind.hm.dev.llm.memorySections = lib.mkAfter (lib.optional (directories != [ ]) ''
      ## Shared scratch directories

      Configured scratch locations shared across host and Yolo sessions:

      ${lib.concatMapStringsSep "\n" renderDirectory directories}

      If the task permits writes and a directory is writable in this session,
      create a unique subdirectory for the task. Clean up only what this task
      created. Never remove a shared scratch root or use it for secrets or
      durable output.
    '');
  };
}
