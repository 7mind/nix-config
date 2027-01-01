{ pkgs }:
let
  evaluated = import (pkgs.path + "/nixos/lib/eval-config.nix") {
    inherit pkgs;
    system = pkgs.stdenv.hostPlatform.system;
    specialArgs.cfg-meta.isLinux = true;
    modules = [ ../modules/nix-generic/fonts.nix ];
  };
in
pkgs.runCommand "font-coverage" {
  nativeBuildInputs = [ pkgs.fontconfig ];
  FONTCONFIG_FILE = pkgs.makeFontsConf {
    fontDirectories = evaluated.config.fonts.packages;
    impureFontDirectories = [ ];
    includes = [ ];
  };
} ''
  export XDG_CACHE_HOME="$TMPDIR/cache"
  for code in 130f0 13189 130ee 1316d 13188 13199 131a6 131a3 131a8 13191 131a4 131a7 131ac 130e0; do
    if ! fc-list ":charset=$code" | grep -q .; then
      echo "No configured font covers U+$code" >&2
      exit 1
    fi
  done
  touch "$out"
''
