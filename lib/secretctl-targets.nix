{ lib, flake }:
let
  policy = flake.secretctlPolicy or { };
  rekeyFileName = import ./age-rekey-file-name.nix;
  root = "${toString flake.outPath}/";
  relative =
    value:
    let
      path = toString value;
    in
    assert lib.assertMsg (lib.hasPrefix root path)
      "secretctl: path is outside the configuration flake: ${path}";
    lib.removePrefix root path;

  deployment =
    {
      storageDir,
      hostPubkey,
      masterRecipients,
      secrets,
    }:
    {
      inherit hostPubkey masterRecipients;
      storageDir = relative storageDir;
      files = lib.mapAttrsToList (
        name: secret:
        let
          sourceDigest = builtins.hashFile "sha256" secret.rekeyFile;
        in
        {
          source = relative secret.rekeyFile;
          inherit sourceDigest;
          destination = rekeyFileName {
            inherit hostPubkey sourceDigest;
            name = secret.name or name;
          };
        }
      ) secrets;
    };

  configuredTarget =
    { age, enabled }:
    assert lib.assertMsg enabled "secretctl: age is not enabled for this target";
    assert lib.assertMsg (
      age.rekey.storageMode == "local"
    ) "secretctl: this target does not use local rekey storage";
    deployment {
      storageDir = age.rekey.localStorageDir;
      inherit (age.rekey) hostPubkey;
      masterRecipients = map (key: key.pubkey) age.rekey.masterIdentities;
      secrets = lib.filterAttrs (_: secret: secret.rekeyFile != null && !secret.intermediary) age.secrets;
    };
  hosts = flake.nixosConfigurations // flake.darwinConfigurations;
in
{
  host = lib.mapAttrs (
    _: host:
    configuredTarget {
      inherit (host.config) age;
      enabled = host.config.smind.age.enable;
    }
  ) hosts;

  home = lib.mapAttrs (
    name: home:
    let
      inherit (home.config) age;
      inherit (flake.homeMeta.${name}) hostname username;
      alternative =
        if home.config.smind.hm.globals.owner == username then
          "host ${hostname}"
        else
          "user ${hostname} ${username}";
    in
    assert lib.assertMsg (
      !(home.config.smind.hm.age.runtimeOnly or false)
    ) "secretctl: this profile consumes host ciphertext; run `secretctl rekey ${alternative}` instead";
    configuredTarget {
      inherit age;
      enabled = age.enable;
    }
  ) flake.homeConfigurations;

  user = lib.mapAttrs (
    _: host:
    lib.mapAttrs (
      user: source:
      deployment {
        inherit (source) storageDir;
        inherit (host.config.age.rekey) hostPubkey;
        secrets = lib.filterAttrs (
          _: secret: (secret.enable or true) && !(secret.intermediary or false)
        ) source.secrets;
        masterRecipients =
          (policy.userRecipients or { }).${user}
            or (throw "secretctl: no master recipients declared for user ${user}");
      }
    ) host.config.smind.age.userRekeySources
  ) hosts;
}
