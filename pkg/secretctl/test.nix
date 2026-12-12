{
  lib,
  stdenv,
  runCommand,
  python3,
  age,
  git,
  openssh,
  age-plugin-tpm,
}:
let
  source = ../../tests/home-age-fixtures/new/secrets/tester;
  root = toString source;
  secret = name: rekeyFile: {
    inherit name rekeyFile;
    intermediary = false;
  };
  token = secret "token" (source + "/token.age");
  wrapped = secret "wrapped" (source + "/second.age") // {
    intermediary = true;
  };
  deployed = secret "deployed" null // {
    file = throw "planning must not evaluate runtime ciphertext";
  };
  rekey = {
    hostPubkey = "fixture deployment public key";
    masterIdentities = [
      {
        pubkey = "fixture master public key";
        identity = throw "planning must not evaluate the private identity";
      }
    ];
    storageMode = "local";
    localStorageDir = root + "/rekeyed/fixture";
  };
  cfg = {
    age = {
      inherit rekey;
      secrets = { inherit token wrapped deployed; };
      enable = true;
    };
    smind.age = {
      enable = true;
      userRekeySources.alice = {
        storageDir = root + "/rekeyed/fixture-alice";
        secrets = { inherit token; };
      };
    };
  };
  flake = {
    outPath = root;
    nixosConfigurations.fixture.config = cfg;
    darwinConfigurations.mac.config = cfg;
    homeConfigurations = {
      "alice@native-x86_64".config = cfg;
      "alice@fixture-x86_64".config = cfg // {
        smind.hm.age.runtimeOnly = true;
        smind.hm.globals.owner = "someone-else";
      };
    };
    homeMeta."alice@fixture-x86_64" = {
      hostname = "fixture";
      username = "alice";
    };
    secretctlPolicy.userRecipients.alice = [ "fixture user public key" ];
  };
  targets = import ../../lib/secretctl-targets.nix { inherit lib flake; };
  hostFile = lib.head targets.host.fixture.files;
  userFile = lib.head targets.user.fixture.alice.files;
  operatorPackages =
    package: settings:
    (lib.evalModules {
      specialArgs.cfg-flakes.secretctl = package;
      modules = [
        ../../modules/nix-generic/age-operator-tools.nix
        {
          options.environment.systemPackages = lib.mkOption {
            type = lib.types.listOf lib.types.package;
          };
          config.environment.systemPackages = [ git ];
        }
        settings
      ];
    }).config.environment.systemPackages;
  ordinary = operatorPackages (throw "target-only hosts must not evaluate the operator package") { };
  operator = operatorPackages age { smind.age.operatorTools.enable = true; };
  check =
    assert builtins.length targets.host.fixture.files == 1;
    assert hostFile.source == "token.age";
    assert hostFile.sourceDigest == builtins.hashFile "sha256" token.rekeyFile;
    assert targets.host.mac.files == targets.host.fixture.files;
    assert targets.home."alice@native-x86_64".files == targets.host.fixture.files;
    assert
      userFile == hostFile && targets.user.fixture.alice.storageDir != targets.host.fixture.storageDir;
    assert targets.user.fixture.alice.masterRecipients == flake.secretctlPolicy.userRecipients.alice;
    assert !(builtins.tryEval targets.home."alice@fixture-x86_64").success;
    assert ordinary == [ git ];
    assert builtins.length operator == 2 && builtins.elem git operator && builtins.elem age operator;
    true;
in
assert check;
runCommand "secretctl-tests"
  {
    nativeBuildInputs = [
      python3
      age
      git
      openssh
    ]
    ++ lib.optionals stdenv.hostPlatform.isLinux [ age-plugin-tpm ];
  }
  ''
    python3 -m unittest discover -s ${./.} -v
    touch "$out"
  ''
