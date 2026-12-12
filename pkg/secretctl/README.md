# secretctl

`secretctl` operates on one age target at a time. It does not activate a
configuration, commit, push, or update the flake lock. Use the `secretctl`
package or run it from a configuration flake that imports `lib.mkFlake`:

```sh
nix run .#secretctl -- plan rekey host workstation
nix run .#secretctl -- rekey host workstation --stage  # Linux with default TPM enrollment
nix run .#secretctl -- rekey home alice@workstation-x86_64 --identity /secure/alice.agekey
nix run .#secretctl -- rekey user workstation alice --identity /secure/alice.agekey
```

For trusted operator machines, `smind.age.operatorTools.enable = true` puts
`secretctl` on the system `PATH` on NixOS and nix-darwin. It is off by default
and does not provision any identity, TPM enrollment, or checkout.

Run from the consuming checkout or set `--flake-dir DIR` before the command.
`--offline` and `--override-input INPUT REF` go before the command as well.
The rekey target must use local storage. A Home Manager profile that consumes
host ciphertext is not a native rekey target; the diagnostic names the host or
host/user command to use. Host rekey never includes additional users. The
operator can supply a plaintext identity (`--identity`), another TPM
enrollment (`--tpm-dir`), or a password backup (`--password-key`). With no
identity flag, operations that need a key use the Linux TPM enrollment in
`$HOME/.age`. On other platforms, choose an identity explicitly. A failed
unlock never tries another method. Secretctl reports the identity source and
path on stderr, followed by the public recipient fingerprint once verified.
Plaintext identity files must be private and outside the checkout and Nix store.

New ciphertext is published only after all pending inputs have decrypted and
re-encrypted successfully. Publication is atomic per file, not across the set;
Git staging happens after publication. `--stage` stages only the paths written
by this invocation. Existing destination files are not validated or rewritten
without `--force`. The tool does not delete obsolete ciphertext; a removed or
rotated recipient may still be able to read older ciphertext, including from
Git history. Rotate the underlying credential when revoking access.

## Configured secret audit

```sh
nix run .#secretctl -- audit
```

The table lists configured NixOS, Darwin, and Home Manager age bindings, including
host-backed homes, additional users, disabled bindings, and intermediaries. It
separates the source editing policy, the rekey masters, and the declared
deployment recipient. The identities shown are abbreviated public fingerprints,
not private identity paths or a test of who can decrypt the current ciphertext.

`missing` means a known source has no editing policy. A dash in `SOURCE` means
the binding does not declare a managed source; `external` means the declared
source is outside the flake. Audit does not evaluate deployed ciphertext paths,
scan for unreferenced files, unlock keys, or modify the checkout.
It evaluates one target at a time; if any target cannot be evaluated, it keeps
the available rows, names the failed targets, and exits nonzero.

## Source policy and editing

The consuming flake can declare public policy, for example:

```nix
secretctlPolicy = {
  userRecipients.alice = [ aliceMasterPubkey ];
  sourceRecipients = {
    "secrets/alice" = [ aliceMasterPubkey ];
    "secrets/alice/shared.age" = [ aliceMasterPubkey recoveryPubkey ];
  };
};
```

`userRecipients` applies to users declared by `smind.age.additionalUserOnlySecrets`.
Host and native home targets use their own evaluated `age.rekey` recipients.
`sourceRecipients` is explicit per path; the longest matching path wins.
Do not put generated ciphertext inside an editable source policy scope.

```sh
secretctl edit secrets/alice/token.age  # Linux with default TPM enrollment
secretctl recipients set secrets/alice/token.age \
  --from-recipient "$OLD_MASTER_PUBLIC_KEY" --identity /secure/old.agekey
```

`edit` opens a private plaintext file in `$VISUAL` or `$EDITOR`, then encrypts
changed content to the declared recipients. Use an editor configured not to
persist plaintext through swap, backups, history, plugins, or clipboard
synchronization. Linux uses `/dev/shm`; Darwin uses a private temporary directory
on disk. Cleanup is not secure erasure and cannot run after `SIGKILL`. Do not
change declared recipients as a side effect of ordinary editing. For an
intentional change, update policy, then run `recipients set` and rekey its
consumers. No command guesses who could decrypt an existing file.

## TPM enrollment on Linux

```sh
secretctl tpm enroll --backup /secure/master-key.age --expected-recipient "$MASTER_PUBLIC_KEY"
secretctl tpm verify --expected-recipient "$MASTER_PUBLIC_KEY"
```

Use the existing passphrase-protected backup. `--tpm-dir` defaults to `$HOME/.age`
for these two commands. Enrollment verifies TPM decryption before publication;
use `--replace` explicitly to refresh an existing enrollment. The backup is
not changed. Keep it separately. The tool does not initialize or clear TPM
hardware, change PCR policy, or enroll disk unlock.
