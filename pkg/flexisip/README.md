# Flexisip (Nix package)

Belledonne Communications Flexisip 2.6.3, built against:

- nixpkgs `linphonePackages` (bctoolbox, ortp, belr, belle-sip, mediastreamer2, liblinphone, …)
  with `liblinphone` overridden to linphone-sdk 5.5.41 (scope bump in `default.nix`).
- Vendored sofia-sip pin `5c6c07e` (Flexisip 2.6.3 submodule; GitLab-only, under `vendor/`).
  The separate conference package still uses `02b6544`.
- XXE-patched libxsd pin `a2ca5f36` (GitLab-only submodule; fetched at build time, unchanged since 2.6.1).

Upstream’s flake is a **dev shell only** (x86_64, no package output). This package is the deployable unit.

## Build

```bash
nix build --impure --expr '
let pkgs = (builtins.getFlake (toString ./.)).pkgs.${builtins.currentSystem};
in pkgs.callPackage ./pkg/flexisip/default.nix { }
'
```

Or via the repo overlay: `pkgs.flexisip` on any host that imports `modules/nixos/overlay.nix`.

## Notes

- **MWI**: Flexisip 2.6.3's B2BUA uses the aggregate Message Waiting Indication counters available since the Linphone SDK 5.5.36 era; SDK 5.5.13 lacks these APIs. This is a floor, not an exact pairing — the build additionally requires `linphone::Call::getReplaces` (`linphone_call_get_replaces`, SDK >= 5.5.41), so `pkg/flexisip` pins `liblinphone` to linphone-sdk 5.5.41: exactly the SDK commit flexisip 2.6.3 vendors as its `linphone-sdk` submodule (`daf849c3e` = tag 5.5.41). All other scope components stay on nixpkgs' 5.5.36.
- **Recording / echo**: not provided by Flexisip itself. See `modules/nixos/flexisip.nix`.
- **Refreshing sofia-sip vendor**: the pin is only on `gitlab.linphone.org`. From a host that can reach it:

  ```bash
  rev=5c6c07ea2814958aac00e02158d57097e080b158
  name=bc-sofia-sip-5c6c07e
  tmp=$(mktemp -d)
  curl -fL -o "$tmp/sofia-pin.tgz" \
    "https://gitlab.linphone.org/BC/public/external/sofia-sip/-/archive/$rev/sofia-sip-$rev.tar.gz"
  (umask 002; mkdir "$tmp/$name"
   tar --no-same-permissions -xzf "$tmp/sofia-pin.tgz" -C "$tmp/$name" --strip-components=1)
  tar --format=ustar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner \
    -cf - -C "$tmp" "$name" | gzip -n > "pkg/flexisip/vendor/$name.tar.gz"
  rm -rf "$tmp"
  ```
