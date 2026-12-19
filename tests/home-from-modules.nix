{ flake }:
let
  lib = flake.inputs.nixpkgs.lib;
  globals = flake.globals;
  publicSource = flake.inputs.nix-config or flake;
  paths = globals.pathsFor flake;
  build = globals.make-home-from-modules { inputs = flake.inputs; self = flake; };
  host = {
    hostname = "external-workstation";
    system = "x86_64-linux";
    homeDirectories.alex = "/srv/homes/alex";
    globals.isDesktop = false;
  };
  profile = { smind-hm, ... }: {
    imports = smind-hm.imports;
    smind.hm.roles.server = true;
    home.sessionVariables.EXTERNAL_PROFILE = "explicit";
  };
  home = build { modules = [ profile ]; username = "alex"; inherit host; };
  config = home.value.config;
  gpuEnabled = hardware: settings: (home.value.extendModules {
    modules = [ { smind.hm.globals.hw = hardware; } settings ];
  }).config.smind.hm.tmux.gpu.enable;
  nvidia.nvidia.enable = true;
  amd.amd.gpu.enable = true;
  intel.intel.gpu.enable = true;
  # Integrated hosts consume only .modules: no standalone inputs, self, or
  # architecture may be forced merely to select and apply those modules.
  lazy = globals.make-home-from-modules {
    inputs = throw "Standalone inputs were forced";
    self = throw "Standalone self was forced";
  } {
    modules = [ { home.sessionVariables.EXTERNAL_PROFILE = "lazy"; } ];
    username = "alex";
    host = builtins.removeAttrs host [ "system" "hostname" ];
  };
  legacy = globals.make-home { inputs = flake.inputs; self = flake; } {
    source = "root";
    username = "alex";
    inherit host;
  };
in
# WA @specified: inspect the returned metadata/modules.
assert lib.assertMsg (paths.root == publicSource.outPath) "Public paths must retain the public flake source identity";
assert lib.assertMsg (builtins.getContext paths.root == builtins.getContext publicSource.outPath) "Public paths must retain the public flake source context";
assert lib.assertMsg (home.name == "alex@external-workstation-x86_64" && home.hostname == host.hostname && home.username == "alex") "Explicit-module instances must preserve naming and metadata";
assert lib.assertMsg (builtins.length home.modules == 2 && builtins.length legacy.modules == 2) "Both builders must append exactly one host-context module";
# BG @specified: evaluate real Home Manager configuration, context, and assertions.
assert lib.assertMsg (config.home.username == "alex" && config.home.homeDirectory == "/srv/homes/alex" && !config.smind.hm.globals.isDesktop) "Explicit modules must receive the supplied host context";
assert lib.assertMsg (config.home.sessionVariables.EXTERNAL_PROFILE == "explicit") "Explicit profile modules must be evaluated";
assert lib.assertMsg (!config.smind.hm.tmux.gpu.enable && lib.all (hardware: gpuEnabled hardware { }) [ nvidia amd intel (nvidia // amd // intel) ])
  "The GPU indicator must default to on when NVIDIA, AMD, or Intel graphics are declared";
assert lib.assertMsg (!(gpuEnabled (nvidia // amd // intel) { smind.hm.globals.isLaptop = true; }))
  "The GPU indicator must remain opt-in on laptops";
assert lib.assertMsg (!(gpuEnabled nvidia { smind.hm.tmux.gpu.enable = false; }))
  "An explicit opt-out must override the GPU indicator default";
assert lib.assertMsg (builtins.filter (a: !a.assertion) config.assertions == [ ]) "Explicit-module configuration must pass assertions";
assert lib.assertMsg ((builtins.head lazy.modules).home.sessionVariables.EXTERNAL_PROFILE == "lazy" && (builtins.elemAt lazy.modules 1).home.homeDirectory == "/srv/homes/alex") "Integrated modules must not force standalone evaluation";
true
