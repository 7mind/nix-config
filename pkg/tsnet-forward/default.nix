{ lib, buildGoModule }:
buildGoModule {
  pname = "tsnet-forward";
  version = "0.1.0";
  src = lib.cleanSourceWith {
    src = ./.;
    filter = path: _: builtins.elem (baseNameOf path) [ "go.mod" "go.sum" "main.go" "main_test.go" ];
  };
  vendorHash = "sha256-R4DhYfEhBNUHEP4zjUDIYY3NTPHSbHAWuQTlfRMIJ/A=";
  env.CGO_ENABLED = 0;
  meta.mainProgram = "tsnet-forward";
}
