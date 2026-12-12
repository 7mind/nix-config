{
  config,
  lib,
  cfg-meta,
  ageUserSecret,
  ...
}:

let
  cfg = config.smind.age;
  # Runtime path for TPM-decrypted master key (setup script writes here)
  defaultIdentityPath = if cfg-meta.isLinux then "/dev/shm/age-master-key" else "/tmp/age-master-key";
  hasMasterIdentity = cfg.masterIdentity.pubkey != null;

  owner = config.smind.host.owner;
  group = if cfg-meta.isLinux then "users" else "staff";
  defaultSecretsFileFor = secretOwner: "${cfg-meta.paths.secrets}/${secretOwner}/age-secrets.nix";
  ownerSecretsFile = if cfg.secretsFile != null then cfg.secretsFile else defaultSecretsFileFor owner;
  loadSecretsFile =
    secretOwner: secretsFile:
    if builtins.pathExists secretsFile then
      import secretsFile {
        inherit cfg-meta group;
        owner = secretOwner;
      }
    else
      { };
  rekeyFileName = import ../../lib/age-rekey-file-name.nix;
  userRekeySources = lib.genAttrs cfg.additionalUserOnlySecrets (user: {
    secrets = loadSecretsFile user (defaultSecretsFileFor user);
    storageDir = "${cfg-meta.paths.secrets}/rekeyed/${cfg-meta.hostname}-${user}";
  });
  rekeyedUserSecrets =
    user:
    let
      inherit (userRekeySources.${user}) secrets storageDir;
      rekeyedSecretFor =
        name:
        let
          secret = builtins.getAttr name secrets;
          secretName = secret.name or name;
          filename = rekeyFileName {
            inherit hostPubkey;
            name = secretName;
            sourceDigest = builtins.hashFile "sha256" secret.rekeyFile;
          };
          file = "${storageDir}/${filename}";
        in
        builtins.removeAttrs secret [ "rekeyFile" ]
        // {
          # Keep existence checks on the runtime file, not metadata the rekey
          # tool needs in order to create that file in the first place.
          file = assert lib.assertMsg (builtins.pathExists secret.rekeyFile) ''
            smind.age.additionalUserOnlySecrets: source secret for age.secrets."${user}/${secretName}" does not exist: ${toString secret.rekeyFile}
          '';
          assert lib.assertMsg (builtins.pathExists file) ''
            smind.age.additionalUserOnlySecrets: rekeyed secret for age.secrets."${user}/${secretName}" not found, run `secretctl rekey user ${cfg-meta.hostname} ${user}` and stage the results.
              rekeyed secret path: ${file}
          '';
          file;
          name = "${user}/${secretName}";
        };
    in
    builtins.listToAttrs (
      map (name: {
        name = "${user}/${name}";
        value = rekeyedSecretFor name;
      }) (builtins.attrNames secrets)
    );
  standardOwnerSecrets = loadSecretsFile owner ownerSecretsFile;
  standardOwnerSecretNames = builtins.attrNames standardOwnerSecrets;
  # fnmatch-style glob over secret names: `*` matches any run of characters,
  # `?` any single character; a pattern must match the whole name.
  globRegex =
    glob:
    "^"
    + lib.concatMapStrings
      (
        c:
        if c == "*" then ".*"
        else if c == "?" then "."
        else if builtins.match "[a-zA-Z0-9_-]" c != null then c
        else "\\" + c
      )
      (lib.stringToCharacters glob)
    + "$";
  matchesGlob = glob: name: builtins.match (globRegex glob) name != null;
  matchesAny = patterns: name: builtins.any (glob: matchesGlob glob name) patterns;
  unmatchedOwnerSecretPatterns = builtins.filter
    (glob: !(builtins.any (name: matchesGlob glob name) standardOwnerSecretNames))
    (cfg.owner-secrets.include ++ cfg.owner-secrets.exclude);
  keepOwnerSecret =
    name:
    let
      included = matchesAny cfg.owner-secrets.include name;
      excluded = matchesAny cfg.owner-secrets.exclude name;
    in
    if included && excluded then cfg.owner-secrets.precedence == "include"
    else if included then true
    else if excluded then false
    else cfg.owner-secrets.include == [ ];
  loadOwnerSecrets = owner != null && cfg.enable && cfg.load-owner-secrets;
  ownerSecrets = if loadOwnerSecrets then lib.filterAttrs (name: _: keepOwnerSecret name) standardOwnerSecrets else { };
  loadAdditionalUserOnlySecrets = cfg.enable && cfg.additionalUserOnlySecrets != [ ];
  additionalUserOnlySecrets = builtins.foldl' (acc: user: acc // rekeyedUserSecrets user) { } (
    lib.unique cfg.additionalUserOnlySecrets
  );
  hostPubkey = config.age.rekey.hostPubkey;
  # agenix-rekey's "not yet configured" placeholder; treat as unset here.
  agenixRekeyDummyPubkey = "age1qyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqs3290gq";
  hostPubkeySet = hostPubkey != null && hostPubkey != "" && hostPubkey != agenixRekeyDummyPubkey;
  hostPubkeyPattern = "^ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[0-9A-Za-z+/]+={0,3}$";
in
{
  options.smind.age.load-owner-secrets = lib.mkEnableOption "loading of owner-specific secrets based on smind.host.owner. Typically enabled on desktops, disabled on servers";
  options.smind.age.secretsFile = lib.mkOption {
    type = lib.types.nullOr (lib.types.either lib.types.path lib.types.str);
    default = null;
    description = "Override the owner secret definition file loaded when smind.age.load-owner-secrets is enabled.";
  };

  options.smind.age.owner-secrets = {
    include = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = ''
        Glob patterns (`*` and `?`, matched against the whole secret name)
        selecting which members of the standard owner secrets set
        (smind.age.secretsFile) are loaded. Empty means "no include rule":
        every name passes the include gate. A name matching neither list is
        loaded only when `include` is empty. A name matching both lists is
        resolved by `precedence`.
      '';
    };
    exclude = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = ''
        Glob patterns (`*` and `?`) naming members of the standard owner
        secrets set that must NOT be loaded. Consulted on every name that
        passes the include gate.
      '';
    };
    precedence = lib.mkOption {
      type = lib.types.enum [ "exclude" "include" ];
      default = "exclude";
      description = ''
        Which list wins when a name matches both `include` and `exclude`:
        "exclude" (default) drops the secret, "include" keeps it.
      '';
    };
  };
  options.smind.age.additionalUserOnlySecrets = lib.mkOption {
    type = lib.types.listOf lib.types.str;
    default = [ ];
    description = "Additional users whose pre-rekeyed secrets should be loaded into age.secrets under <user>/... keys.";
  };
  options.smind.age.userRekeySources = lib.mkOption {
    type = lib.types.attrsOf lib.types.raw;
    internal = true;
    readOnly = true;
    description = "Source definitions and storage directories for declared additional users.";
  };

  options.smind.age.masterIdentity = {
    identity = lib.mkOption {
      type = lib.types.str;
      default = defaultIdentityPath;
      description = "Path to the age identity file. Defaults to /dev/shm/age-master-key (Linux) or /tmp/age-master-key (Darwin). The setup script decrypts the TPM-protected key to this location at runtime.";
    };

    pubkey = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Public key corresponding to the identity";
    };
  };

  config = lib.mkMerge [
    {
      smind.age.userRekeySources = if cfg.enable then userRekeySources else { };
      # agenix-rekey merges every node's agePlugins into the flake-wide
      # edit/rekey apps. Its default (age-plugin-yubikey from each host's own
      # pkgs) makes those apps depend on aarch64/darwin builds, so they fail on
      # a machine without cross-arch builders. No master identity here uses a
      # plugin (TPM unwrapping happens in edit-secret before agenix runs).
      age.rekey.agePlugins = lib.mkDefault [ ];

      # Kept for callers that already hold the host secret set. Home Manager
      # modules use the ageUserSecret module argument and smind.hm.globals.age.secrets.
      lib.smind.age.userSecret =
        {
          hmConfig,
          outerConfig,
          ageSecrets ? outerConfig.age.secrets,
          user ? hmConfig.home.username,
        }:
        ageUserSecret { inherit ageSecrets user; };

      assertions = [
        {
          assertion = !hostPubkeySet || builtins.match hostPubkeyPattern hostPubkey != null;
          message = "age.rekey.hostPubkey must be exactly 'ssh-ed25519 <ed25519 base64 key blob>' with no prefix or suffix";
        }
        {
          assertion = !loadOwnerSecrets || standardOwnerSecretNames == [ ] || unmatchedOwnerSecretPatterns == [ ];
          message = "smind.age.owner-secrets patterns matching no standard secret: ${lib.concatStringsSep ", " unmatchedOwnerSecretPatterns}";
        }
      ];
    }
    (lib.mkIf hasMasterIdentity {
      smind.age.enable = lib.mkDefault true;

      age.rekey = {
        masterIdentities = [
          {
            identity = cfg.masterIdentity.identity;
            pubkey = cfg.masterIdentity.pubkey;
          }
        ];
        storageMode = "local";
        localStorageDir = "${cfg-meta.paths.secrets}/rekeyed/${cfg-meta.hostname}";
      };
    })

    (lib.mkIf loadOwnerSecrets {
      age.secrets = ownerSecrets;
    })

    # Load additional user-specific secrets under <user>/... keys for multi-user hosts.
    # These are not rekeyed by the system host target; each user rekeys their
    # own source secrets into private/secrets/rekeyed/<host>-<user>/ first.
    (lib.mkIf loadAdditionalUserOnlySecrets {
      age.secrets = additionalUserOnlySecrets;
    })

    # Fallback for hosts with age disabled or no master identity.
    # agenix-rekey asserts masterIdentities is non-empty, so provide a dummy at
    # mkDefault priority — real config overrides it whenever present,
    # which means update-masterkeys never sees the placeholder. The
    # paired HM module (modules/hm/age.nix) propagates the host projection's
    # masterIdentities instead of setting its own dummy, so the merged
    # ageWrapper stays clean.
    #
    # Safety: the `"age"` pubkey is not a valid age recipient (valid
    # recipients start with `age1...`). If this dummy somehow reached a
    # real rekey operation, `age -e -r age` fails loudly with
    # "unknown recipient type: age" — no secret can ever be encrypted
    # to it. Setting this placeholder is therefore safe.
    (lib.mkIf (!config.smind.age.enable || !hasMasterIdentity) {
      age.rekey = {
        masterIdentities = lib.mkDefault [
          {
            identity = "/does-not-exist";
            pubkey = "age";
          }
        ];
        storageMode = lib.mkDefault "derivation";
      };
    })
  ];
}
