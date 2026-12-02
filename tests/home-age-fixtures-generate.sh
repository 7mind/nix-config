#!/usr/bin/env bash
# Regenerates the committed tests/home-age-fixtures/ snapshot.
#
# Evaluation reads these files (hostPubkey, rekeyed ciphertext lookup, source
# manifests), so they must be source files: reading build outputs during
# evaluation is import-from-derivation, which `nix flake check --no-build`
# forbids. This includes slow.age (32 MiB): refresh-user-secrets accepts only
# flat packaged ciphertext (builtins.path copies), so every manifest file must
# be an eval-readable source file.
#
# Keys are generated fresh on every run; commit the resulting tree together
# with this script. Requires: age, ssh-keygen, sha256sum.
set -euo pipefail
cd -- "$(dirname -- "$0")"
out=home-age-fixtures
rm -rf -- "$out"
mkdir -p -- "$out"

ssh-keygen -q -t ed25519 -N "" -f "$out/host"
cut -d ' ' -f 1-2 "$out/host.pub" | tr -d '\n' > "$out/recipient"
age-keygen -o "$out/master" 2>/dev/null
age-keygen -y "$out/master" > "$out/master.pub"
age-keygen -o "$out/wrong-key" 2>/dev/null
wrong_pub=$(age-keygen -y "$out/wrong-key")
pub_hash=$(sha256sum "$out/recipient" | cut -d ' ' -f 1)
cat > "$out/age-secrets.nix" <<'EOF'
{ cfg-meta, owner, group }: builtins.listToAttrs (map (name: {
  inherit name;
  value = { rekeyFile = "${cfg-meta.paths.secrets}/tester/${name}.age"; inherit owner group; mode = "0440"; };
}) [ "token" "second" ])
EOF
for name in token second other root service; do
  printf 'old-%s\n' "$name" | age -r "$(cat "$out/recipient")" > "$out/system-$name.age"
done
head -c 33554432 /dev/zero | age -r "$(cat "$out/recipient")" > "$out/slow.age"
for variant in new rotated corrupt wrong missing partial; do
  root="$out/$variant/secrets"
  mkdir -p "$root/tester" "$root/rekeyed/fixture" "$root/rekeyed/fixture-tester"
  for name in token second; do
    printf '%s-%s\n' "$variant" "$name" | age -r "$(cat "$out/master.pub")" > "$root/tester/$name.age"
    source_hash=$(sha256sum "$root/tester/$name.age" | cut -d ' ' -f 1)
    hash=$(printf '%s' "$pub_hash$source_hash" | sha256sum | cut -c 1-32)
    file="$root/rekeyed/fixture/$hash-$name.age"
    age -d -i "$out/master" "$root/tester/$name.age" | age -r "$(cat "$out/recipient")" > "$file"
    if [[ $name == token ]]; then
      case "$variant" in
        corrupt) printf 'invalid age file\n' > "$file" ;;
        wrong) printf 'wrong recipient\n' | age -r "$wrong_pub" > "$file" ;;
      esac
    fi
    cp "$file" "$root/rekeyed/fixture-tester/"
    if [[ $variant == missing || ( $variant == partial && $name == token ) ]]; then rm "$file" "$root/rekeyed/fixture-tester/$(basename "$file")"; fi
  done
  cp "$out/age-secrets.nix" "$root/tester/age-secrets.nix"
done
rm -- "$out/wrong-key" "$out/age-secrets.nix"
echo "regenerated $out/"
