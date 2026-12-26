# flurry

A little swarm of flakes. Maintain a directory of related Nix/Git repositories
without publishing your half-written work by accident.

The authoritative source is `nix-config/pkg/flurry`. Flurry is included in
nix-config's default NixOS, nix-darwin and Home Manager package lists; existing
sane-default opt-outs still apply. These declarative defaults take effect when
you next activate your configuration. It is exported as `packages.<system>.flurry`:

```bash
# From nix-config; no host activation required:
nix run .#flurry -- --help
nix build .#flurry
```

Python 3.11+, Git with `check-attr --source` support and Nix with flakes support
are required. GitHub permission queries use `gh`; GitLab queries use `glab`,
authenticated separately for the appropriate host. No Python runtime dependencies.
From the source directory (`pkg/flurry`):

```bash
./bin/flurry --help                 # run directly from this directory
python3 -m flurry --help            # or use the module
python3 -m pip install .            # optional installation; provides flurry
```

A Nix `package.nix` is provided for `pkgs.callPackage ./package.nix { }`.

## Workspace maintenance

Run in the directory containing your flakes, not inside the tool checkout:

```bash
flurry status
flurry graph
flurry plan --preserve
flurry sync                        # require clean source checkouts
flurry sync --preserve              # keep existing edits local
flurry sync --commit staged --message 'Finish the selected work'
flurry sync --commit all --message 'Finish this change'
flurry sync --preserve --exclude 'scratch-*'
```

`--without-committing` is an alias for `--preserve`. **Generated lock changes are
still committed and pushed in preserve mode.** When the fetched baseline is already
an ancestor of the prepared trial HEAD, Flurry retains its commits and merge topology
instead of needlessly replaying local history. Dirty restoration and publication
checks still run. Otherwise Flurry rehearses plain rebase: commit IDs can change,
merge topology and merge-only changes are not preserved, and conflicts can still
require manual reconciliation. This guard is not general merge-preserving rebase
support. `--commit all` includes Git-visible untracked files, so review the
`plan`/`status` output first. It never includes ignored files.

Flurry prepares up to four independent repositories concurrently, including remote
fetches, rebase/restore rehearsals and initial push-ancestry checks. Linked worktrees
sharing Git storage prepare serially. Journal writes stay serialized, and all
preparations must succeed before any source promotion or publication. On failure or
interruption, queued preparations are cancelled and running rehearsals are drained
before releasing the workspace lock; subprocess timeouts still apply. Intentional
user-commit hooks in different repositories may therefore run concurrently.
Lock updates, validation, promotion and publication remain dependency-ordered.

An input declared without a `ref` or a fixed revision, whose provider is a
selected checkout of the workspace, follows the default branch of the repository
Git reads it from. Flurry asks that repository which branch its `HEAD` names
before the rehearsals and again after them, and refuses to publish a provider on
any other branch; a remote whose `HEAD` names no branch needs an explicit `ref` on
the inputs that follow it. The tip of each push destination is read after its
rehearsal, immediately before its promotion and after its push: a destination
that no longer is a fast-forward target of what was rehearsed stops the run.

For A → B → C, Flurry rehearses all Git rebases/restorations first, then publishes
A, updates/checks/commits B's lock and publishes B, then does the same for C.
Consumers' resulting lock revisions must equal the actual prepared/published
provider commits. Inputs pinned by revision or content hash are boundaries,
not requests to rewrite `flake.nix`. Unrelated external dependencies are not deliberately upgraded;
transitive lock nodes can change when a provider changes its own dependencies.

`plan` and `sync --dry-run` enforce the same local dirty-state policy as `sync`:
known blockers fail with a nonzero exit before a run journal is created. This
includes retained staged, unstaged or visible untracked root flake-file edits.
Plans remain local and provisional: no fetch, commit or push. `status`/`graph`
also do not fetch. Remote races, authentication, rebase/restore rehearsals and
later Nix validation can still fail. Use `--json` for structured output and `--root DIR`
to select a workspace explicitly. Global flags may appear before or after the
command. Every subprocess has a configurable `--timeout` (seconds). Use
`--verbose` to log each command Flurry starts to stderr, then its exit status
or failure and elapsed time in seconds. Matching command IDs pair the two lines
when commands overlap. HTTP(S) URL userinfo is redacted; avoid putting secrets
in other arguments. Subprocess output, environment variables, and stdin are not
logged. `--json` still writes only the JSON document to stdout.

`sync` and `resume` end with a line on stderr that gives the elapsed time and,
slowest first, up to five commands that took a second or longer. A `git push`
includes the checkout's own push hooks, and a `nix flake update` the download of
every newly published provider revision; these two usually account for most of a
run.

An error names what it is about: the repository and the step, the file and the
input of a declaration, the configuration file that holds a setting, the journal.
A command that failed is reported with its exit status, its output and its
command line, shell-quoted and without URL credentials. The line can be pasted
into a shell unless an argument holds a control character; it then says that
control characters are shown as escapes:

```text
flurry: application: publishing to origin/refs/heads/main: git failed (1): <output of git>
  command: git -C /work/application -c submodule.recurse=false push --recurse-submodules=no -- origin <commit>:refs/heads/main
Published: library. Not published: application. Run journal/recovery data: /work/.flurry/runs/<run>/run.json
No published history was rolled back.
```

When a checkout changes while it is being rehearsed, the message says what
changed: the working files or index entries by name, `HEAD` or the branch, the
stash, the Git configuration or an attribute file.

Human command output is coloured by default on terminals: repository names and
progress in cyan, clean/success states in green, warnings/dirty changes in yellow,
and errors in red. Redirected output and `--json` stay plain. A nonempty
`NO_COLOR` or `TERM=dumb` disables automatic colouring. Use `--color=always` to
force colour, `--color=never` to disable it, or `--color=auto` for the default;
explicit controls override the environment, but `--json` always stays uncoloured.

For an ordinary, physically clean checkout at or ahead of its freshly fetched
baseline, Flurry compares Git's index, visible untracked paths and raw file
contents/modes with the committed tree. If the commits differ, Git must prove
the baseline is an ancestor. Both trees must have no attribute rules or use only
simple `-whitespace` or `binary` rules. A default global attributes file containing
only simple `merge=driver` rules (such as Mergiraf's) is also supported: its path,
resolved target and contents are rechecked, and this lane does not merge. Other
attribute contexts use the full rehearsal. Ordinary existing source stashes do
not require a dirty rehearsal; Flurry checks their tip and ordered entries without
applying them to the trial. Flurry still makes a private Git trial, evaluates its declarations,
refreshes the selected inputs and runs the configured checks. With nothing to
restore, an unchanged candidate needs no stash or source checkout. Dirty,
rebasing or more complex checkouts use the full preservation rehearsal. New
lock commits still use source commit hooks and recoverable promotion. Every
publication uses a normal source push and verifies the exact remote ref afterward.

Validation defaults to `--check eval` (`nix flake check --no-build`, no lock
writes). `--check full` additionally builds checks; `--check none` explicitly
skips validation and emits a warning. Flurry never activates or deploys anything.

## Update shared input pins

```bash
flurry plan --update-input nixpkgs --update-input home-manager
flurry sync --update-input nixpkgs --update-input home-manager
flurry plan --update-input '*'
```

Repeat `--update-input NAME` for each top-level input to refresh. Flurry resolves
one revision per name and uses it in every selected flake that declares that
input directly. External sources are resolved with Nix before publication and
those revisions are reused on `resume`; a workspace provider uses its verified
published commit instead. `plan` and `sync --dry-run` show the affected flakes,
current pins and how target revisions will be selected, without resolving them.
The JSON plan lists each selected repository and input under `current_pins`.

After a verified push, `sync` and `resume` report changed top-level Git pins
with the previous and new short revisions and UTC source timestamps. JSON and
the run journal include full revisions in each repository’s `input_changes`.
The timestamps come from the corresponding lock entries’ `lastModified` field,
not the time Flurry ran. Missing dates are shown as unavailable (`null` in JSON);
unchanged revisions and `follows` aliases are not reported as upgrades.

A name must match at least one selected direct input. All its declarations
must refer to the same Git repository, ref (including whether the default ref
is used), and subdirectory. Conflicts, fixed `rev`/`narHash` declarations,
non-Git inputs and excluded providers are refused rather than silently
repinned. External resolution uses Nix's direct Git fetchers without CLI
registry redirects (verified on Nix 2.31 and 2.35).

Use the quoted `--update-input '*'` with `plan` or `sync` to select all direct,
explicit mutable Git inputs of included flakes. Unlike named updates, the
wildcard groups by Git source, ref and subdirectory rather than by input name.
Aliases with different names can share a pin; identical names tracking different
refs are pinned separately. The plan lists selected inputs and skips: `follows`
aliases, fixed revisions or hashes, sources not explicitly declared as Git, and
inputs supplied by excluded providers. An empty selection adds no updates; normal synchronization
still applies. Do not combine the wildcard with named updates. On `resume`,
external groups reuse their recorded revisions, just as named inputs do.

Flurry lets Nix regenerate each trial's lock graph, without changing
`flake.nix` or replacing `follows` aliases. Independently locked transitive
inputs are not selected by name, but dependency nodes may change as part of
a requested update. Normal validation, lock commits and pushes still apply.

## Configuration

Configuration is optional. `flurry init` creates `flurry.toml` in the workspace
root without Git, Nix or network access. Defaults exclude nothing and set no
explicit GitLab hosts. Existing files, directories and symlinks are never
overwritten; no checkouts or recovery state are created.

```bash
flurry init --root /path/to/workspace
# Explicitly persist exclusions when initializing another workspace:
flurry init --root /another/workspace --exclude 'wt-*'
```

Example `flurry.toml`:

```toml
version = 1
exclude = ["wt-*", "scratch-*"]
gitlab_hosts = ["gitlab.example.com"]

[repositories.application]
path = "application"
source = "github:example/application"
rebase_onto = "origin/main"
push_remote = "origin"
push_ref = "refs/heads/main"
```

`flurry.local.toml` overlays repository fields for machine-local settings.
Exclusions from both files and repeated `--exclude` flags are additive. Unknown
keys and invalid paths are errors. Exclusion patterns that match no repository
are harmless no-ops, so patterns can cover checkouts that are not currently present.
Paths must remain inside the workspace. Do not put credentials in configuration.

Normally Flurry discovers immediate sibling Git flakes and initialized submodules,
plus local non-flake Git repositories referenced as source inputs. Explicit
repository entries can include other workspace-relative checkouts. It deduplicates
physical aliases, not independent linked worktrees. Ambiguous provider worktrees
require a branch selection or exclusion; merely finding a topic worktree does not
make its HEAD the correct version for an input tracking `main`. Inputs that Nix
fetches without Git are never providers and are left as they are: `path:`,
`file+…`, `tarball+…`, Mercurial (`hg+…`) and attribute sets of those types. A
bare `https://` URL is read as a Git repository, as a remote's URL is; write an
archive as `tarball+https://…`. A reference written as a URL is refused when the
URL carries credentials, whatever would fetch it. Beyond that, Flurry does not
examine a reference that Nix fetches without Git: its parameters are Nix's to
interpret, also when `flurry pull` is given such a reference as its root.

Rebase targets default to each branch's upstream. Push destinations default to the
current branch on its configured push remote/upstream remote. Explicit overrides
are shown in the plan. Pushing a topic branch does not update a `main` input;
branch/ref mismatches and non-fast-forward publication are refused. Separate
fetch/push repository identities are not guessed into equivalence.

An excluded worktree's branch, index and files are not changed. Excluded
checkouts do not need a first commit; `status --json` reports `head: null` for
them until they have one. Included linked worktrees share Git storage, so their
fetches can change shared remote-tracking refs. If no included provider remains,
the excluded repository is a frozen lock boundary, even when it is a non-flake
checkout referenced only transitively. An incompatible update fails explicitly.

## Pull writable dependencies

```bash
flurry pull application --dry-run
flurry pull application
flurry pull github:example/application
```

Here `pull` means **bootstrap sibling checkouts**, not `git pull`. Existing roots
or configured aliases can use short names; otherwise supply an explicit flake
reference. Dependencies are materialized under the invocation's workspace/current
directory. The input graph is discovered from Nix lock metadata, including paths
through read-only or excluded repositories. Only repositories with authenticated,
affirmative code-write permission are cloned. No forks or remote branches are
created, and no trial pushes are used to test permission.

New clones check out branch tips, not historical lock revisions. Existing matching
checkouts are reused without fetch, branch switching or file changes. The discovered
closure belongs to the root's lock graph: it is not a claim that every different
new branch tip has the same dependencies. The plan reports locked revisions,
chosen branches, provenance, permissions, destinations, skips and blockers.

GitHub.com and explicitly configured GitLab hosts use authenticated APIs.
A flake URL cannot authorize sending API credentials to an arbitrary host. Permission evidence refers
to the reported API principal, not proof that a different SSH key/token can push.
Branch protection may still prevent later publication. Archived/disabled repositories
are not writable; unsupported hosts, missing authentication, API failures and
unknown/custom permissions are blockers rather than authorization. GitLab hosts
other than `gitlab.com` must be listed in `gitlab_hosts`; authenticate using
`glab auth login --hostname HOST`. GitHub uses `gh auth login`.

Clone names default to repository basenames. Configure `source` plus `path` to
resolve basename collisions. Existing mismatched directories and symlinks are
never overwritten. Clones are prepared in private temporary siblings and published
with no-clobber rename (Linux and macOS); recursive submodule cloning is disabled.
No-overwrite publication on macOS is implemented but must be validated there;
the Linux path is exercised by the local Git fixtures. Pull also requires an
exclusively used, trusted workspace: path checks do not provide race-proof
confinement against a concurrent writer replacing ancestor directories.

## Safety and recovery

**Run exclusively:** do not edit selected repositories or run other Git operations
while synchronization is executing. Workspace locks coordinate Flurry instances,
not editors, hooks or other tools. Fingerprint checks narrow races; they are not a
filesystem transaction.

Preservation follows Git's content/executable-bit model, including staged versus
unstaged changes, visible untracked files and old stashes—not arbitrary Unix
metadata, ignored file snapshots, ownership, ACLs or timestamps. Preservation
checks and dirty restore are rehearsed in isolated local clones. Required Git
identity/signing settings are retained. Internal checkout/stash/rebase hooks are
disabled; ordinary push hooks run in the source repository. Intentional user and
generated-lock commits run native Git commit hooks from the source's resolved
hooks directory, including local/global/conditional `core.hooksPath` settings.
Hooks run with the **trial checkout and candidate index**, not the dirty source.
Source-side hook scripts and their adjacent helpers remain available; source-only
ignored tools and arbitrary repository-local configuration are not copied.
Hooks must support that isolated context; failures stop the operation without
publishing that candidate. There is no commit-hook bypass, even with `--check none`.

Hooks may validate or edit the commit message, but changing the planned tree,
remaining Git-visible working contents, branch, index or configuration is refused.
Hook-staged extras and formatter rewrites are not silently accepted. Failed trials
are retained for inspection. Hooks are trusted executable code: Flurry does not
sandbox their external side effects, and already-published providers are not
rolled back if a consumer hook rejects its commit.

Initial explicit restrictions:

- Gitlink-bearing parent repositories cannot be synchronized yet. Discovery can
  report them; standalone child worktrees do not grant permission to rewrite pins.
- Effective Git clean/smudge filter attributes, nontrivial `core.autocrlf`,
  source-only attributes, sparse checkout, special index flags, intent-to-add and
  ongoing Git operations are refused where preservation cannot be established
  safely. Unused registered drivers, including global Git LFS, are allowed.
- Preserve mode refuses pre-existing `flake.nix`/`flake.lock` edits that overlap
  generated lock work. Commit/reconcile those files explicitly first.
  `--commit staged` also refuses unstaged or untracked flake edits left outside
  that scope; `--commit all` includes them only when explicitly requested.
- Same-repository and subdirectory-flake publication arrangements are reported
  unsupported instead of assuming a valid ordering. Registry-only input identifiers
  need explicit Git references.

Filter checks cover HEAD/index/worktree views, incoming files, generated locks
and sentinels, and temporary-index capture/checkout contexts. Source/trial global
attribute-file paths must match. Uncaptured/ignored `.gitattributes` affecting
original or incoming paths are refused. Preserved `.gitattributes` changes combined with
incoming attribute-file changes are conservatively refused, even in different
directories or when staged and unstaged changes cancel. Reserved driver names
`unset` and `unspecified` are refused when attribute output is ambiguous.

There is **no atomic transaction across remote repositories**. A provider may
already be published when a consumer's Nix check, lock update or push fails.
Flurry stops and reports what was published; it never force-pushes or automatically
rewrites published history.

Private run journals and trial clones live under `.flurry/runs/RUN_ID/`.
A trial links the object files of its source repository where the file system
allows it and copies them otherwise, so it costs little more than its checked-out
files; Git never rewrites an object file, so neither repository can change the other.
When the workspace is inside a Git worktree, Flurry automatically adds a literal,
workspace-scoped exclusion to Git's local `info/exclude` before journaling. This
also covers existing state, without modifying tracked `.gitignore` or the index.
Tracked state or overriding unignore rules cause an explicit refusal; Flurry does
not silently untrack files or overwrite those rules. Non-Git workspaces need no
Git metadata changes.

If the final commit and rehearsed staged, unstaged and untracked state already
match the original checkout, Flurry revalidates the source and publishes without
stashing or checking it out again. Lock updates, configured checks and normal
hook-honoring pushes still run. No source recovery refs are needed in this case.

For checkouts that need promotion, Git recovery refs under `refs/flurry/RUN_ID/`
retain captured original state and prepared commits until all selected pushes
have been verified. Successful runs
remove their own `stash`, `remaining` and `prepared` refs using expected-object-ID
checks and an atomic transaction per repository. Cleanup does not alter branches,
user stashes or checkout contents. A cleanup failure is reported, not silently
counted as success; already-published history is never rolled back.

After recording completion in the journal, Flurry removes only this run's trial
clones, still holding the workspace lock. A trial removal error warns on stderr
without changing the successful publication result or stopping cleanup of the
other trials. The completed journal is kept and the run cannot be resumed.

Runs that fail or are interrupted before completion is recorded retain their
trial clones and any recovery refs that have not already been cleaned. Do not
delete them while investigating a failure. They can contain unpublished source
content; keep the state directory private.

```bash
flurry resume RUN_ID               # repeat original --exclude flags, if any
```

Resume checks configuration, repository inventory and exact checkout checkpoints,
then creates a fresh validated plan. Added repositories are not silently enrolled. This safely rechecks uncertain pushes instead of blindly replaying
them. Changed checkouts require a new reviewed plan. Interrupted promotion is
not automatically reset: inspect the journal, retained original/prepared refs and
owned stash before manual recovery. In particular, never apply a recovery stash
over unrelated newer edits. Resume creates a new run: on success it removes only
that new run's refs and trial clones, leaving the earlier run's recovery data for
inspection. Historical refs, private journals and trial clones from earlier runs
are not automatically pruned.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

The suite uses controllable local Git remotes and real Nix where available, plus
permission/API fixtures and narrow dummies. It does not contact GitHub/GitLab or
operate on your workspace repositories. Real-Nix tests report a skip when Nix is
unavailable; the sync leg can be explicitly disabled with `FLURRY_REAL_NIX=0`.
The Nix package's build-time checks run the non-Nix leg; run the full command above
in a Nix-enabled development environment for complete verification.
