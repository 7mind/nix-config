{
  pkgs,
  package,
  sudoPaths,
  hostAdminPath,
}:

let
  inherit (pkgs) lib;
in
pkgs.writeShellApplication {
  name = "tmux-run-nvtop";
  text = ''
    run_nvtop() {
      local sudo_path
      local -a sudo_paths=(${lib.escapeShellArgs sudoPaths})
      for sudo_path in "''${sudo_paths[@]}"; do
        [[ -x "$sudo_path" ]] || continue
        ${lib.optionalString (hostAdminPath != null) ''
          if [[ -x ${lib.escapeShellArg hostAdminPath} ]]; then
            "$sudo_path" -n -H -u root -- ${lib.escapeShellArg hostAdminPath}
            return
          fi
        ''}
        "$sudo_path" -H -u root -- ${lib.escapeShellArg (lib.getExe package)}
        return
      done
      printf 'No host sudo executable found for NVTOP.\n' >&2
      return 127
    }

    run_nvtop || {
      status=$?
      printf '\nNVTOP via sudo failed (exit %d).\n' "$status" >&2
      if [[ -t 0 ]]; then
        printf 'Press Enter to close.\n' >&2
        IFS= read -r _ || true
      fi
      exit "$status"
    }
  '';
}
