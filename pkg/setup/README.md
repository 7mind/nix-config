# setup

Builds and deploys a configuration flake, locally or over SSH. `setup --help`
lists the options. The default builds each selected host’s standalone Home
Manager profiles. `--system` builds NixOS and nix-darwin systems, and `--hm-only`
selects the invoking user’s persistent Home Manager profile.

It prints the git, nix, ssh and sudo commands that change something before it
runs them, and what those commands print stays on the terminal. Lookups (`nix
eval` of the metadata, `git rev-parse` and the like) are not printed.

With `--system`, `-s` updates the system generation and activates the built
closure; `-b` sets up the next boot on Linux and only builds Darwin targets.
Linux system deployments over SSH use root; Darwin uses `sudo` on the target.
`--list` lists hosts, `--query` probes their running systems without switching,
and `+GROUP` expands to the group’s hosts on the invoking machine’s platform.
In `--hm-only` mode the group is the invoking username.

Profiles use Home Manager’s own `activate` by default. `--switch-package`
(and `--hm-only`) instead builds and runs `switchPackage/bin/switch-home`.
On an integrated NixOS host it refreshes target secrets before selecting the
persistent profile; a full NixOS switch must have installed the integration.
`--hm-only` cannot be combined with `--boot` or `--rekey`.

`-t [USER@]ADDR` discovers the host to build or switch in a Home Manager mode.
`--host-override HOST=[USER@]ADDR` routes a selected remote host during a switch
or boot and refuses a different hostname. `--query` also honors the address.
Without a configured address,
`--allow-short-host` explicitly permits SSH by short name. Remote activation
uses a PTY with terminal stdin; in batch mode, SSH and any target sudo must
already be authorized noninteractively.

## Running it from a configuration flake

A flake made with `lib.mkFlake` exports the tool as `packages.<system>.setup`.
Another flake that has this one as an input exports it itself:

```nix
packages.setup = inputs.nix-config.packages.${system}.setup;
```

The checkout keeps a launcher, so that `./setup -s` runs the version its lock
file pins:

```bash
#!/usr/bin/env bash
set -euo pipefail
root=$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
# "." and not the path: a directory name with a # or a ? in it would be cut as
# a flake reference.
cd -- "$root"
exec nix --extra-experimental-features 'nix-command flakes' --option warn-dirty false \
  run --no-write-lock-file .#setup -- --flake-dir "$root" "$@"
```

What follows from starting it through the flake:

- The flake has to evaluate as far as that package before setup does anything.
  A checkout whose `flake.nix` or `flake.lock` does not parse gets Nix's error,
  not one of setup's.
- `--offline` reaches the Nix commands that setup runs, not the `nix run` that
  starts setup. That one needs no network while the pinned tool is in the
  store. Nothing keeps it there: a garbage collection removes it, and so does
  a lock file that pins another one, and the next start then builds it, with
  whatever of its inputs has to be fetched.
- When the sync at the start of a run brings commits, setup asks the flake for
  `setup` again. If that is another package than the one running, the pinned
  one is started with the same arguments and finishes the run; this happens at
  most once per run. A flake that does not export the tool keeps the running
  one, with a line saying so.

Without a launcher: `nix run .#setup -- -s` in the checkout, or anywhere with
`--flake-dir DIR` or `NIX_CONFIG_FLAKE_DIR`.

## What the flake provides

| Output | Read | Content |
| --- | --- | --- |
| `hostMeta.<hostname>` | `--system` | `platform` (`linux` or `darwin`), `group`, and optionally `fqn` |
| `nixosConfigurations.<hostname>.config.system.build.toplevel` | for each selected Linux system | the NixOS closure |
| `darwinConfigurations.<hostname>.system` | for each selected Darwin system | the nix-darwin closure |
| `agenix-rekey-hosts.<hostname>.<system>.rekey` | `--system --rekey` without a policy program | the host’s agenix-rekey app |
| `homeMeta.<profile>` | profile modes | `hostname`, `username`, `platform` for `--hm-only` group expansion, and optionally `signingKey` or `systemProfile` (below) |
| `homeConfigurations.<profile>.activationPackage` | for each selected profile, by default | built here; its `activate` runs as the profile's account |
| `homeConfigurations.<profile>.switchPackage` | for each selected profile with `--switch-package` or `--hm-only` | built instead of `activationPackage`; its `bin/switch-home /etc/smind/home-manager /etc/NIXOS` runs as the profile's account |
| `agenix-rekey-homes.<profile>.<system>.rekey` | with `--rekey` | the agenix-rekey app configured for that one profile |
| `systemConfigs.<hostname>` | for a selected profile of this host that has a `systemProfile` | a derivation that holds the installer |
| `packages.<system>.setup` | after a sync that brought commits | the tool the checkout pins |

`lib.mkFlake` provides the system and Home Manager outputs and the setup
package; the optional Home Manager attributes are not added automatically.

`homeMeta.<profile>`:

- `hostname`: the short name (`hostname -s`) of the machine the profile is for.
- `username`: the Unix account that owns it. Setup activates the profile as
  that account, through `sudo -H -u` when it is not the account setup runs as
  (on another host: the account it logs in as).
- `signingKey`, optional, `null` or `{ secretKeyFile; publicKey; }`: the Nix
  signing key with which the deploying machine signs the profile's closure
  before copying it to another host, whose `trusted-public-keys` lists the
  public half. `secretKeyFile` is an absolute path as a string, never a Nix
  path, which would copy the key into the store; it must lie outside the
  checkout. Setup refuses a key file that does not derive `publicKey`. This
  attribute is read only for profiles that are about to be copied, one at a
  time, so it may come from the profile's configuration.
- `systemProfile`, optional, `{ installer; }`: the profile needs
  `systemConfigs.<hostname>` in place on its host, as root, before it is
  activated. `installer` is the path of a program inside that derivation.
  `installer --check` exits 0 and prints `ready` when nothing is to be done,
  or anything else when `installer --apply` has to run, which setup does with
  `sudo -H`. Another exit status of `--check` is a refusal: the run stops
  there, before any activation, and shows what the installer printed.
  A system profile is deployed only from the host itself, together with a
  profile that names it. This attribute is read for all profiles at once, so it
  must not depend on a profile's configuration.

## Checkout policy

- `--rekey-with PROGRAM` delegates `--system --rekey` to a trusted checkout
  program. It runs with the selected checkout as cwd and receives
  `[--offline] -- HOST...`. Setup stages files before the hook and again
  before building. The hook owns unlocking and cleaning up its master
  identities; without one, rekey uses the configured agenix apps directly.
- `--sign-with-sudo NIX FILE` uses the named system Nix executable and local
  root-only key to sign closures before copying. The target still verifies
  signatures; `--no-check-sigs` explicitly skips both signing and that check.
  Keep the key file outside the checkout. A missing local key produces a
  warning and lets the target decide whether it already trusts the closure. Without this option, profile-specific
  signing uses `homeMeta` as described above.
- `--attic FILE` uses the host’s `attic-push-closure` command and the configured
  local inhibit marker to suppress per-build pushes. Concurrent setup builds
  share the marker; the last one removes it. A marker not owned by setup's
  current locking protocol is not replaced. `--no-cache` and `--offline`
  disable bulk publishing; the marker is still used during builds when its
  parent directory exists.
- Operations target the selected Git checkout, not a nested submodule.
  `--no-git` disables sync, commit and push but still stages files for Nix.
  With autosave enabled, commits only happen after a successful build and any
  requested activation.

## What comes from where

The package brings bash, coreutils, `flock`, grep, sed, git and `resock` and puts them
ahead of the caller's `PATH`, so the tests exercise the same programs that a
run uses. Some commands are the machine's own on purpose: `nix`, which has to
suit the local daemon and store; `ssh`, which reads the caller's configuration
and agent; `sudo`, which only works as the system's setuid binary; `hostname`,
and the `id` that names the account setup runs as, since a program from the
store cannot ask the host's directory services (sssd, LDAP, systemd-homed).
An activation on the machine setup runs on is started with the `PATH` setup
itself was started with, without the package's programs.

ShellCheck is part of the flake check, not of the package's build: a newer
ShellCheck with a new finding fails the check and leaves the tool buildable.

Out-links of the builds are kept as GC roots under
`${XDG_STATE_HOME:-~/.local/state}/nix-config/`: `builds` for standalone
profiles, `home-builds` for `--hm-only`, and `system-builds` for `--system`.
Repeat `--build-on HOST` to restrict the builds to the selected configured
builders. A short name must identify a single remote builder; name the local
host explicitly to allow local build jobs as well.

## Tests

The flake check `setup` runs ShellCheck and `tests/test_setup.py` against the
built package, with stand-ins for `nix`, `ssh`, `sudo`, `hostname` and `id`
and a real git. The stand-in for `nix` does not apply the functions that
setup hands to `nix eval` (`host-lines.nix`, `meta-lines.nix`, `signing-key-line.nix`); what they
make of a flake's metadata is asserted in `tests/default.nix`, when the check
is evaluated. For work on `setup.sh`:

```bash
export SETUP=$(nix build .#setup --no-link --print-out-paths)/bin/setup
python3 -m unittest discover -s pkg/setup/tests
python3 pkg/setup/tests/mutations.py
```

`tests/mutations.py` is the negative control of the tests: a list of single
changes to the program, each of which must fail the suite. It takes a minute
or two and is not part of the flake check. A change to `setup.sh` that moves
one of the listed lines has to move it in that list too; the run reports an
entry that no longer applies.
