{
  hostPubkey,
  sourceDigest,
  name,
}:
let
  pubkeyHash = builtins.hashString "sha256" hostPubkey;
  identHash = builtins.substring 0 32 (builtins.hashString "sha256" (pubkeyHash + sourceDigest));
in
"${identHash}-${name}.age"
