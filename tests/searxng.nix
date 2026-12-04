{ pkgs }:
let
  searchPkgs = pkgs.extend (import ../pkg/searxng/overlay.nix);
  package = searchPkgs.callPackage ../pkg/searxng { };
  python = searchPkgs.python3.withPackages (_: [ package ]);
in
pkgs.runCommand "searxng-config-handler-test" { nativeBuildInputs = [ python ]; } ''
  python3 ${./searxng-config.py} -v
  touch "$out"
''
