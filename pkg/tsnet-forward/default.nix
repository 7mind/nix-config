{ lib, buildGoModule }:
buildGoModule {
  pname = "tsnet-forward";
  version = "0.1.0";
  src = lib.cleanSourceWith {
    src = ./.;
    filter = path: _: builtins.elem (baseNameOf path) [ "go.mod" "go.sum" "main.go" "main_test.go" ];
  };
  # An exit node keeps the private and Tailscale ranges on request
  # (-exit-node-private-ranges); tsnet hands UDP flows that no listener takes
  # to a fallback handler, as it does for TCP (the exit node's UDP relay).
  modPostBuild = ''
    patch -p1 -d vendor/tailscale.com < ${./exit-node-private-ranges.patch}
    patch -p1 -d vendor/tailscale.com < ${./tsnet-fallback-udp.patch}
  '';
  vendorHash = "sha256-9HoT7bs6VsVMmXKEdoLN9VWM2FKA9Dk34eTRXdyUKAw=";
  env.CGO_ENABLED = 0;
  meta.mainProgram = "tsnet-forward";
}
