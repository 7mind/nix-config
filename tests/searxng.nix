{ pkgs }:
let
  settings = import ../pkg/searxng/settings.nix;
  searchPkgs = pkgs.extend (import ../pkg/searxng/overlay.nix);
  package = searchPkgs.callPackage ../pkg/searxng { };
  python = searchPkgs.python3.withPackages (_: [ package ]);
  enabled = map (engine: engine.name) (builtins.filter (engine: !engine.disabled) settings.engines);
  disabled = map (engine: engine.name) (builtins.filter (engine: engine.disabled) settings.engines);
in
# BA @specified: reusable policy contains no deployment settings.
assert builtins.attrNames settings == [ "default_doi_resolver" "engines" "search" "server" "use_default_settings" ];
assert settings.use_default_settings;
assert settings.server == { method = "GET"; };
assert settings.search == {
  formats = [ "html" "json" ];
  autocomplete = "brave";
  favicon_resolver = "duckduckgo";
};
assert settings.default_doi_resolver == "sci-hub.st";
assert enabled == [ "bing" "brave" "duckduckgo" "google" "yahoo" "yandex images" "crowdview" "fynd" "gmx" "zapmeta" "ddg definitions" ];
assert disabled == [ "resulthunter" "yep" "privacywall" "yacy" "fastbot" "fireball" "qwant" "wikidata" ];
pkgs.runCommand "searxng-policy" { nativeBuildInputs = [ python ]; } ''
  python3 ${./searxng-config.py} -v
  touch "$out"
''
