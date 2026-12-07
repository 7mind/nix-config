{ config, cfg-meta, lib, pkgs, ... }:

{
  options = {
    smind.hm.ssh.enable = lib.mkEnableOption "SSH client configuration";
  };

  config = lib.mkMerge [
    (lib.mkIf config.programs.ssh.enable {
      home.file.".ssh/config".force = true;

      # https://github.com/nix-community/home-manager/issues/322
      home.activation.fixSshConfigPermissions = lib.hm.dag.entryAfter [ "linkGeneration" ] ''
        sshConfig="$HOME/.ssh/config"
        if [[ -L "$sshConfig" ]]; then
          source="$(readlink -f "$sshConfig")"
          if [[ "$source" == /nix/store/* ]]; then
            run rm -f "$sshConfig"
            run install -m 0600 "$source" "$sshConfig"
          fi
        fi
      '';
    })

    (lib.mkIf config.smind.hm.ssh.enable {
      # The `resock` zsh function below shells out to this binary.
      home.packages = lib.mkIf cfg-meta.isLinux [ pkgs.resock ];

      # there is programs.ssh.startAgent = true, but it conflicts with gnome keychain and ssh forwarding
      programs.ssh = {
        enable = true;
        enableDefaultConfig = false;
        settings."*" = {
          AddKeysToAgent = "yes";
          IgnoreUnknown = "UseKeychain";
          UseKeychain = "yes";
        };
        # Git hosting is reached as user "git". One shared connection per host removes the
        # SSH handshake (about a second) from every Git command after the first. "final"
        # also covers hosts whose "User git" is set by another block, and lets any earlier
        # value win. Keepalives end a shared connection that died silently.
        settings.git-hosting = {
          header = "Match final user git";
          ControlMaster = "auto";
          ControlPath = "~/.ssh/control-%C";
          ControlPersist = "5m";
          ServerAliveInterval = 15;
          ServerAliveCountMax = 2;
        };
      };

      programs.zsh.envExtra = lib.mkIf (cfg-meta.isLinux && config.services.ssh-agent.enable) ''
        if [ -z "$SSH_AUTH_SOCK" ] || ! [ -S "$SSH_AUTH_SOCK" ]; then
          export SSH_AUTH_SOCK="''${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/ssh-agent"
        fi
      '';

      # `resock`: manually re-point SSH_AUTH_SOCK at a live agent. The probe
      # logic lives in `pkg/resock/resock.sh` (packaged as the `resock`
      # binary); this shell function is only the `eval` glue that applies the
      # child's `export SSH_AUTH_SOCK=...` output to the current shell.
      # Interactive quirk: `command resock` bypasses function recursion.
      programs.zsh.initContent = lib.mkIf cfg-meta.isLinux ''
        resock() {
          emulate -L zsh
          local out
          if out=$(command resock "$@"); then
            eval "$out"
          fi
        }
      '';
    })
  ];
}
