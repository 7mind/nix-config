# What setup hands to `nix eval .#homeMeta."PROFILE" --apply`: the signing key
# of that profile as SECRET_KEY_FILE<TAB>PUBLIC_KEY, or nothing.
profile: let key = profile.signingKey or null; in
  if key == null then "" else "${key.secretKeyFile}\t${key.publicKey}"
