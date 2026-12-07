# What setup hands to `nix eval .#homeMeta --apply`: one line per profile,
# PROFILE<TAB>USER<TAB>HOST<TAB>PLATFORM<TAB>INSTALLER, the last empty for a profile that
# comes without a system profile.
meta: builtins.concatStringsSep "" (map
  (name: let profile = meta.${name}; in
    "${name}\t${profile.username}\t${profile.hostname}\t${profile.platform or "unknown"}\t${(profile.systemProfile or { installer = ""; }).installer}\n")
  (builtins.attrNames meta))
