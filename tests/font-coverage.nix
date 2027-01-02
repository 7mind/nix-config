{ pkgs }:
let
  evaluated = import (pkgs.path + "/nixos/lib/eval-config.nix") {
    inherit pkgs;
    system = pkgs.stdenv.hostPlatform.system;
    specialArgs.cfg-meta.isLinux = true;
    modules = [
      ../modules/nix-generic/fonts.nix
      { fonts.enableDefaultPackages = true; }
    ];
  };
  requested = evaluated.config.smind.fonts.defaults;
  explicit = evaluated.extendModules {
    modules = [ { smind.fonts.defaults = requested; } ];
  };
  fontConfig = pkgs.makeFontsConf {
    fontDirectories = [ ];
    impureFontDirectories = [ ];
    includes = [ "${evaluated.config.environment.etc.fonts.source}/conf.d" ];
  };
  withoutNoto = pkgs.writeText "without-noto.conf" ''
    <fontconfig>
      <include>${fontConfig}</include>
      <selectfont><rejectfont><glob>${pkgs.noto-fonts}/*</glob></rejectfont></selectfont>
    </fontconfig>
  '';
in
assert pkgs.lib.assertMsg (explicit.config.fonts.fontconfig.defaultFonts == requested)
  "Explicit host font preferences must reach Fontconfig unchanged";
pkgs.runCommand "font-coverage" {
  nativeBuildInputs = [ pkgs.fontconfig ];
  FONTCONFIG_FILE = fontConfig;
} ''
  export XDG_CACHE_HOME="$TMPDIR/cache"
  for family in sans-serif serif monospace; do
    original=$(FONTCONFIG_FILE=${withoutNoto} fc-match -f '%{file}' "$family")
    current=$(fc-match -f '%{file}' "$family")
    if [[ -z "$original" || "$current" != "$original" ]]; then
      echo "Noto changed $family from $original to $current" >&2
      exit 1
    fi
  done
  for code in 130f0 13189 130ee 1316d 13188 13199 131a6 131a3 131a8 13191 131a4 131a7 131ac 130e0; do
    if ! fc-list ":charset=$code" | grep -q .; then
      echo "No configured font covers U+$code" >&2
      exit 1
    fi
  done
  touch "$out"
''
