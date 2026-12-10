{ lib, buildGoModule }:
buildGoModule {
  pname = "tsnet-forward";
  version = "0.1.0";
  src = lib.cleanSourceWith {
    src = ./.;
    filter = path: _: builtins.elem (baseNameOf path) [ "go.mod" "go.sum" "main.go" "main_test.go" ];
  };
  # An exit node keeps the RFC 1918 ranges on request (-exit-node-private-ranges).
  modPostBuild = ''
    patch -p1 -d vendor/tailscale.com < ${./exit-node-private-ranges.patch}
  '';
  vendorHash = "sha256-cajWiVCV0DuGbwbvnrp2IrSKHLX+exM8/ZSoFUeN4ks=";
  env.CGO_ENABLED = 0;
  meta.mainProgram = "tsnet-forward";
}
