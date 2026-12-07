# Build and deploy the standalone Home Manager profiles of a configuration
# flake. README.md beside this file says which flake outputs it reads.
#
# The git, nix, ssh and sudo commands that change something are printed before
# they run, and what any command prints reaches the terminal as it is: nothing
# is captured, summarised or withheld. Lookups (nix eval of the flake's
# metadata, git rev-parse and the like) are not printed.
#
# default.nix packages this text: bash with errexit, nounset and pipefail, and
# coreutils, grep, sed, git and resock on PATH ahead of the caller's. nix, ssh,
# sudo and hostname are the caller's own. Three names between @ signs are
# replaced there, each by one shell word.

usage() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS] [HOST...]

Build and deploy the standalone Home Manager profiles of a configuration flake.

A HOST is a hostname the flake declares profiles for; all of its profiles are
selected, one per Unix account. If no HOST is specified, builds the current
host (${THISHOST}).

Options:
  --flake-dir DIR   The checkout of the configuration flake (default:
                    \$NIX_CONFIG_FLAKE_DIR, else the current directory)
  -s, --switch      Activate the profiles after building, each as its Unix
                    account (through sudo for accounts other than yours)
  -t, --target-host [USER@]ADDR
                    Deploy the host at this ssh address (repeatable). The host
                    is asked for its hostname, which selects its profiles.
                    Builds stay here; -s copies the closures there (nix copy)
                    and activates them over ssh.
  -u, --user NAME   Select only the profiles of this Unix account (repeatable)
  -k, --rekey       Rekey the age secrets of the selected profiles before
                    building (agenix-rekey; needs the master identity)
  -r, --refresh     Update flake inputs before building
  -n, --no-git      Skip git sync, commit and push (the working tree is
                    still staged with git add: nix only sees what git knows)
  -np, --no-push    Sync and commit locally but skip git push
  -m, --message=MSG Custom git commit message (default: "autosave (<host> / <os>)")
  -l, --list        List known profiles and exit
  --offline         Pass --offline to nix (no network fetches); also skips
                    the upstream sync (fetch and rebase) and the push
  -nrs, --no-resock Skip SSH_AUTH_SOCK probing (keep whatever the shell set)
  -ncs, --no-check-sigs
                    Pass --no-check-sigs to nix copy and do not sign closures
                    (for a target that does not trust this host's signing key
                    but trusts the ssh account)
  -v, --verbose     Enable verbose output (set -x)
  -h, --help        Show this help message

Without -s nothing is activated: the profiles are built and kept as GC roots
under ${ROOTS}.

Git:
  Unless -n is given, setup first fetches upstream and rebases the current
  branch (local changes are stashed and re-applied; --offline skips this),
  and after a successful run commits everything in the working tree and
  pushes it. A failed rebase, build or activation stops setup before the
  commit. The push goes to the upstream branch of the same name; a branch
  without one is committed and not pushed.

Remote hosts:
  A profile for which the flake names a signing key has its closure signed
  with that key before the copy; the key is checked before anything is built.
  Activation of another account's profile needs sudo on the target.

Examples:
  $(basename "$0")                  # Build the profiles of the current host
  $(basename "$0") -s               # Build and activate them
  $(basename "$0") -n               # Build without git operations
  $(basename "$0") -s -u alice      # Only alice's profile
  $(basename "$0") -k -s            # Rekey, build and activate
  $(basename "$0") -r -s            # Update flake inputs, build and activate
  $(basename "$0") buildbox         # Build the profiles of another host
  $(basename "$0") -s -t alice@buildbox.example
                         # Build here, then copy to and activate on that host
  $(basename "$0") --list           # Show every profile and its host
EOF
}

THISHOST="$(hostname -s)"
# The store path of the package this text runs from.
SELF="$(dirname -- "$(dirname -- "$(realpath -- "${BASH_SOURCE[0]}")")")"
# The PATH of whoever started setup, without the programs the package put
# ahead of it: what an activation, or another setup, is started with, and where
# the machine's own answers come from.
TOOLS=@tools@
CALLER_PATH="${PATH#"${TOOLS}:"}"
# The checkout of the configuration flake and the name it goes by in messages;
# set by main.
FLAKE_DIR="${NIX_CONFIG_FLAKE_DIR:-$PWD}"
LABEL=""
# Out-links of the builds: GC roots that keep the last build of every profile.
ROOTS="${XDG_STATE_HOME:-${HOME}/.local/state}/nix-config/builds"
ORIGINAL_ARGS=("$@")

# Hosts whose nix.conf does not enable flakes yet can still run setup. The
# working tree is dirty until setup commits it at the end: no warning for that.
export NIX_CONFIG="${NIX_CONFIG:+${NIX_CONFIG}
}extra-experimental-features = nix-command flakes
warn-dirty = false"

HOSTS=()
USERS=()
# --target-host addresses, and what each of them reported about itself.
TARGET_ADDRS=()
TARGET_HOSTS=()
TARGET_LOGINS=()
DO_SWITCH=false
DO_REKEY=false
DO_REFRESH=false
DO_GIT=true
DO_PUSH=true
DO_LIST=false
DO_OFFLINE=false
DO_RESOCK=true
DO_CHECK_SIGS=true
MESSAGE=""
VERBOSE=false
NIX_ARGS=()

# All declared profiles (flake output homeMeta), as parallel arrays; the last
# one holds the installer of the system profile a profile comes with (empty:
# none).
PROFILES=()
PROFILE_USERS=()
PROFILE_HOSTS=()
PROFILE_INSTALLERS=()
# The selected profiles: indices into PROFILES, then per selected profile its
# built closure and the signing key the flake names for it (empty: none).
SELECTED=()
CLOSURES=()
SIGNING_KEYS=()
# This host's system profile (flake output systemConfigs), if a selected
# profile comes with one: its closure and the installer inside it.
SYSTEM_PROFILE=""
SYSTEM_INSTALLER=""

# The functions for nix eval --apply (meta-lines.nix, signing-key-line.nix):
# homeMeta as lines of PROFILE<TAB>USER<TAB>HOST<TAB>INSTALLER, and the signing
# key of one profile as SECRET_KEY_FILE<TAB>PUBLIC_KEY.
# shellcheck disable=SC2016
META_LINES=@metaLines@
# shellcheck disable=SC2016
SIGNING_KEY_LINE=@signingKeyLine@

# Runs as the owner of a profile, on the host of the profile; $1 is the closure.
# sudo gives the owner neither nix on PATH nor a login session. The activation
# needs both: nix to install the profile, and the owner's runtime directory and
# session bus to reach the owner's systemd user manager (SYSTEMCTL_FORCE_BUS:
# over that bus rather than the manager's private socket).
# shellcheck disable=SC2016
ACTIVATE='set -eu
export HOME_MANAGER_BACKUP_EXT=hmbak
export PATH="$HOME/.nix-profile/bin:/nix/var/nix/profiles/default/bin:$PATH"
runtime=/run/user/$(id -u)
if [ -d "$runtime" ]; then
  export XDG_RUNTIME_DIR="$runtime"
  if [ -S "$runtime/bus" ]; then
    export DBUS_SESSION_BUS_ADDRESS="unix:path=$runtime/bus" SYSTEMCTL_FORCE_BUS=1
  fi
fi
cd /
exec "$1/activate"'

# Shapes of private keys that must not reach an autosave commit.
PRIVATE_KEY_PATTERN='AGE-SECRET-KEY-1[A-Z0-9]{58}|-----BEGIN ([A-Z0-9]+ )*PRIVATE KEY-----|ghp_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{82}'

PHASE="starting"

phase() {
    PHASE="$*"
    echo "==> $*"
}

die() {
    echo "Error: $*" >&2
    exit 1
}

# The EXIT trap.
# shellcheck disable=SC2329
report_failure() {
    local status=$?
    if [[ $status -ne 0 ]]; then
        echo "==> Failed (exit ${status}) during: ${PHASE}" >&2
    fi
}

# Quote words for a shell: for the one that ssh starts on the other side, and
# for a reader who wants to type a printed command.
quote() {
    local single="'" escaped="'\\''" word out=""
    for word in "$@"; do
        out+="${out:+ }'${word//$single/$escaped}'"
    done
    printf '%s' "$out"
}

# Print a command the way it can be typed.
show() {
    local word line='    $'
    for word in "$@"; do
        if [[ "$word" =~ ^[A-Za-z0-9_@%+=:,./-]+$ ]]; then
            line+=" ${word}"
        else
            line+=" $(quote "$word")"
        fi
    done
    echo "$line"
}

# Print a command, then run it. Not for command substitutions, which would
# capture the printed line: there, show the command first.
run() {
    show "$@"
    "$@"
}

contains() {
    local needle="$1" item
    shift
    for item in "$@"; do
        if [[ "$item" == "$needle" ]]; then
            return 0
        fi
    done
    return 1
}

# Index into TARGET_* of a host that is deployed over ssh; fails for a host
# that is deployed here.
target_index() {
    local i
    for i in "${!TARGET_HOSTS[@]}"; do
        if [[ "${TARGET_HOSTS[$i]}" == "$1" ]]; then
            echo "$i"
            return 0
        fi
    done
    return 1
}

parse_args() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --flake-dir)
                [[ $# -ge 2 && -n "$2" && "$2" != -* ]] || die "--flake-dir expects a directory"
                FLAKE_DIR="$2"
                shift 2
                ;;
            --flake-dir=*)
                [[ -n "${1#*=}" ]] || die "--flake-dir expects a directory"
                FLAKE_DIR="${1#*=}"
                shift
                ;;
            -s|--switch)
                DO_SWITCH=true
                shift
                ;;
            -t|--target-host)
                [[ $# -ge 2 && -n "$2" && "$2" != -* ]] || die "--target-host expects [USER@]ADDR"
                TARGET_ADDRS+=("$2")
                shift 2
                ;;
            --target-host=*)
                [[ -n "${1#*=}" ]] || die "--target-host expects [USER@]ADDR"
                TARGET_ADDRS+=("${1#*=}")
                shift
                ;;
            -u|--user)
                [[ $# -ge 2 && -n "$2" && "$2" != -* ]] || die "--user expects a Unix account name"
                USERS+=("$2")
                shift 2
                ;;
            --user=*)
                [[ -n "${1#*=}" ]] || die "--user expects a Unix account name"
                USERS+=("${1#*=}")
                shift
                ;;
            -k|--rekey)
                DO_REKEY=true
                shift
                ;;
            -r|--refresh)
                DO_REFRESH=true
                shift
                ;;
            -n|--no-git)
                DO_GIT=false
                shift
                ;;
            -np|--no-push)
                DO_PUSH=false
                shift
                ;;
            -m|--message)
                [[ $# -ge 2 && -n "$2" ]] || die "--message requires a value"
                MESSAGE="$2"
                shift 2
                ;;
            --message=*|-m=*)
                MESSAGE="${1#*=}"
                shift
                ;;
            -l|--list)
                DO_LIST=true
                shift
                ;;
            --offline)
                DO_OFFLINE=true
                NIX_ARGS=(--offline)
                shift
                ;;
            -nrs|--no-resock)
                DO_RESOCK=false
                shift
                ;;
            -ncs|--no-check-sigs)
                DO_CHECK_SIGS=false
                shift
                ;;
            -v|--verbose)
                VERBOSE=true
                shift
                ;;
            -h|--help)
                usage
                exit 0
                ;;
            -*)
                echo "Error: Unknown option: $1" >&2
                echo "Use --help for usage information." >&2
                exit 1
                ;;
            *)
                if ! contains "$1" "${HOSTS[@]}"; then
                    HOSTS+=("$1")
                fi
                shift
                ;;
        esac
    done

    if [[ -z "$MESSAGE" ]]; then
        MESSAGE="autosave ($(hostname) / $(uname))"
    fi
}

add_all() {
    # Nix only sees files that git knows about.
    run git add .
}

# git add would mark a conflicted file as resolved, and the autosave would then
# commit its conflict markers.
check_no_conflicts() {
    local unmerged
    unmerged=$(git diff --name-only --diff-filter=U)
    if [[ -n "$unmerged" ]]; then
        echo "Error: the checkout has unresolved merge conflicts; resolve them first:" >&2
        echo "    ${unmerged//$'\n'/$'\n'    }" >&2
        exit 1
    fi
}

load_profiles() {
    phase "Loading Home Manager profile metadata"
    add_all
    local lines name user host installer
    lines=$(nix eval --raw ".#homeMeta" --apply "$META_LINES" "${NIX_ARGS[@]}")
    while IFS=$'\t' read -r name user host installer; do
        if [[ -n "$name" ]]; then
            PROFILES+=("$name")
            PROFILE_USERS+=("$user")
            PROFILE_HOSTS+=("$host")
            PROFILE_INSTALLERS+=("$installer")
        fi
    done <<< "$lines"
}

list_profiles() {
    load_profiles
    echo "Known profiles:"
    printf "  %-36s %-18s %s\n" "HOST" "USER" "PROFILE"
    printf "  %-36s %-18s %s\n" "----" "----" "-------"
    local i
    for i in "${!PROFILES[@]}"; do
        printf "  %-36s %-18s %s\n" "${PROFILE_HOSTS[$i]}" "${PROFILE_USERS[$i]}" "${PROFILES[$i]}"
    done | sort
}

# Ask every --target-host which host it is: the address is only a route, the
# profiles belong to the hostname the machine itself reports.
resolve_targets() {
    local addr report host login
    local identify='hostname -s && id -un'
    for addr in "${TARGET_ADDRS[@]}"; do
        phase "Asking ${addr} which host it is"
        show ssh "$addr" "$identify"
        # shellcheck disable=SC2029  # a fixed command for the remote shell
        report=$(ssh "$addr" "$identify" | tail -n 2)
        host=$(sed -n 1p <<< "$report")
        login=$(sed -n 2p <<< "$report")
        [[ -n "$host" && -n "$login" ]] || die "unexpected answer from ${addr}: ${report}"
        if contains "$host" "${TARGET_HOSTS[@]}"; then
            die "two --target-host addresses lead to the same host '${host}'"
        fi
        echo "    ${addr} is ${host}, logged in as ${login}"
        TARGET_HOSTS+=("$host")
        TARGET_LOGINS+=("$login")
        if ! contains "$host" "${HOSTS[@]}"; then
            HOSTS+=("$host")
        fi
    done

    if [[ ${#HOSTS[@]} -eq 0 ]]; then
        HOSTS=("$THISHOST")
    fi
}

select_profiles() {
    PHASE="Selecting the profiles of: ${HOSTS[*]}"
    local host user i found
    for host in "${HOSTS[@]}"; do
        if ! contains "$host" "${PROFILE_HOSTS[@]}"; then
            echo "Error: Unknown host '$host'" >&2
            echo "Use --list to see known hosts." >&2
            exit 1
        fi
        if [[ "$DO_SWITCH" == "true" && "$host" != "$THISHOST" ]] && ! target_index "$host" >/dev/null; then
            echo "Error: Host '$host' is not this machine (${THISHOST}), refusing to activate its profiles here" >&2
            echo "Use --target-host [USER@]ADDR to deploy it over ssh." >&2
            exit 1
        fi
        found=false
        for i in "${!PROFILES[@]}"; do
            if [[ "${PROFILE_HOSTS[$i]}" != "$host" ]]; then
                continue
            fi
            if [[ ${#USERS[@]} -gt 0 ]] && ! contains "${PROFILE_USERS[$i]}" "${USERS[@]}"; then
                continue
            fi
            SELECTED+=("$i")
            found=true
        done
        [[ "$found" == "true" ]] || die "host '$host' has no profile for: ${USERS[*]}"
    done

    for user in "${USERS[@]}"; do
        found=false
        for i in "${SELECTED[@]}"; do
            if [[ "${PROFILE_USERS[$i]}" == "$user" ]]; then
                found=true
            fi
        done
        [[ "$found" == "true" ]] || die "no selected host (${HOSTS[*]}) has a profile for user '$user'"
    done
}

selected_names() {
    local i names=()
    for i in "${SELECTED[@]}"; do
        names+=("${PROFILES[$i]}")
    done
    echo "${names[*]}"
}

# Before anything is built: this machine holds the key that the flake names for
# every profile about to be copied, so a missing or wrong key does not surface
# after the builds, as a copy the target rejects.
check_signing_keys() {
    if [[ "$DO_SWITCH" != "true" || "$DO_CHECK_SIGS" != "true" || ${#TARGET_HOSTS[@]} -eq 0 ]]; then
        return 0
    fi
    phase "Checking the signing keys of the profiles to copy"
    local n i name line file public derived
    for n in "${!SELECTED[@]}"; do
        i="${SELECTED[$n]}"
        name="${PROFILES[$i]}"
        SIGNING_KEYS[n]=""
        if ! target_index "${PROFILE_HOSTS[$i]}" >/dev/null; then
            continue
        fi
        line=$(nix eval --raw ".#homeMeta.\"${name}\"" --apply "$SIGNING_KEY_LINE" "${NIX_ARGS[@]}")
        if [[ -z "$line" ]]; then
            echo "    Warning: the flake names no signing key for ${name}; the target must already trust its closure (or retry with -ncs)."
            continue
        fi
        file="${line%%$'\t'*}"
        public="${line#*$'\t'}"
        [[ "$file" != "$FLAKE_DIR"/* ]] || die "signing key ${file} of ${name} is inside the checkout, where the autosave would commit it"
        [[ -r "$file" ]] || die "signing key ${file} of ${name} is not readable on this machine"
        echo "    \$ nix key convert-secret-to-public < ${file}"
        derived=$(nix key convert-secret-to-public < "$file")
        [[ "$derived" == "$public" ]] || die "signing key ${file} does not match the public key declared for ${name} (${public})"
        echo "    ${name}: ${public}"
        SIGNING_KEYS[n]="$file"
    done
}

# Fetch upstream and rebase the current branch onto it. Local uncommitted
# changes (if any) are stashed and re-applied, so the build always runs on top
# of the latest upstream. Any failure aborts the whole setup before any build
# starts; the working tree is left clean (rebase aborted, stash restored)
# whenever possible.
sync_repo() {
    local repo="$1"
    local label="$2"

    if ! git -C "$repo" rev-parse --git-dir >/dev/null 2>&1; then
        echo "    ${label}: not a git repository, skipping upstream sync"
        return 0
    fi

    local branch
    if ! branch=$(git -C "$repo" symbolic-ref --short HEAD 2>/dev/null); then
        echo "    ${label}: detached HEAD, fetching only (no rebase target)"
        run git -C "$repo" fetch origin || {
            echo "Error: failed to fetch ${label}" >&2
            return 1
        }
        return 0
    fi

    local remote
    remote=$(git -C "$repo" config "branch.${branch}.remote" 2>/dev/null || true)
    [[ -z "$remote" ]] && remote="origin"

    phase "Syncing ${label} (${branch}) with ${remote}"
    run git -C "$repo" fetch "$remote" || {
        echo "Error: failed to fetch ${label} from ${remote}" >&2
        return 1
    }

    if ! git -C "$repo" rev-parse --verify '@{u}' >/dev/null 2>&1; then
        echo "    ${label}: no upstream configured for '${branch}', skipping rebase"
        return 0
    fi

    local behind
    behind=$(git -C "$repo" rev-list --count 'HEAD..@{u}')
    if [[ "$behind" == "0" ]]; then
        echo "    ${label}: already up to date"
        return 0
    fi
    echo "    ${label}: ${behind} commit(s) behind upstream, rebasing..."

    local stashed=false stash_before
    stash_before=$(git -C "$repo" rev-parse --quiet --verify refs/stash || true)
    if [[ -n "$(git -C "$repo" status --porcelain)" ]]; then
        echo "    ${label}: stashing local changes..."
        run git -C "$repo" stash push -u -m "setup: pre-sync WIP" || {
            echo "Error: cannot stash local changes in ${label}; commit or stash them manually and re-run" >&2
            return 1
        }
        # git can find nothing to save (changes only inside an embedded
        # repository, say) and still succeed; a pop would then take an older,
        # unrelated entry.
        if [[ "$(git -C "$repo" rev-parse --quiet --verify refs/stash || true)" != "$stash_before" ]]; then
            stashed=true
        fi
    fi

    if ! run git -C "$repo" rebase '@{u}'; then
        run git -C "$repo" rebase --abort || true
        if [[ "$stashed" == "true" ]]; then
            run git -C "$repo" stash pop || true
        fi
        echo "Error: automatic rebase of ${label} onto upstream failed (conflicts); resolve manually and re-run. No builds were started." >&2
        return 1
    fi

    if [[ "$stashed" == "true" ]]; then
        run git -C "$repo" stash pop || {
            echo "Error: ${label} was rebased, but stashed changes could not be re-applied; the stash entry was kept (see 'git -C ${repo} stash list'). Resolve manually." >&2
            return 1
        }
    fi

    echo "    ${label}: rebased onto upstream"
}

do_git_sync() {
    if [[ "$DO_GIT" != "true" ]]; then
        return 0
    fi
    if [[ "$DO_OFFLINE" == "true" ]]; then
        phase "Skipping upstream sync (--offline)"
        return 0
    fi

    PHASE="Syncing ${LABEL} with upstream"
    local before
    before=$(git rev-parse --quiet --verify HEAD || true)
    sync_repo "$FLAKE_DIR" "$LABEL" || exit 1
    if [[ "$before" != "$(git rev-parse --quiet --verify HEAD || true)" ]]; then
        restart_if_replaced
    fi
}

# The commits a sync brought can pin another version of this tool. The rest of
# the run then belongs to that version: it is started with the same arguments,
# once.
restart_if_replaced() {
    if [[ -n "${NIX_CONFIG_SETUP_RESTARTED:-}" ]]; then
        return 0
    fi
    # ".": a path that held a # or a ? would not survive as a flake reference.
    local pinned
    if ! pinned=$(nix eval --raw ".#setup" "${NIX_ARGS[@]}" 2>/dev/null); then
        echo "    ${LABEL}: this flake's setup package (nix eval .#setup) does not evaluate; going on with the setup that is running"
        return 0
    fi
    if [[ "$pinned" == "$SELF" ]]; then
        return 0
    fi
    phase "Upstream changed the setup tool, restarting it"
    export NIX_CONFIG_SETUP_RESTARTED=1
    # The directory last: an earlier, relative --flake-dir no longer resolves.
    show nix run ".#setup" "${NIX_ARGS[@]}" -- "${ORIGINAL_ARGS[@]}" --flake-dir "$FLAKE_DIR"
    PATH="$CALLER_PATH" exec nix run ".#setup" "${NIX_ARGS[@]}" -- "${ORIGINAL_ARGS[@]}" --flake-dir "$FLAKE_DIR"
}

# The commit below takes everything in the working tree and the push
# publishes it: stop when a staged change adds something shaped like a private
# key. A net for accidents, not a secret scanner.
check_staged_secrets() {
    # --text: .gitattributes marks *.age as binary, and an identity can have
    # that name. grep -a: that puts the bytes of every staged binary file into
    # the stream, and without it grep stops printing lines at the first NUL.
    # The matching lines are counted, never kept or printed: under -v a
    # variable holding them would be traced.
    local count
    count=$(git diff --cached --text --no-color --no-ext-diff -U0 | grep -a -E '^\+' | grep -a -E -c -- "$PRIVATE_KEY_PATTERN" || true)
    if [[ "$count" != "0" ]]; then
        echo "Error: a staged change adds what looks like a private key (age identity, PEM private key or GitHub token); not committing. Candidates:" >&2
        git diff --cached --text --name-only -G"$PRIVATE_KEY_PATTERN" | sed 's/^/    /' >&2
        echo "Keep private keys outside the checkout, or commit by hand and re-run with -n." >&2
        exit 1
    fi
}

commit_and_push() {
    if [[ "$DO_GIT" != "true" ]]; then
        return 0
    fi

    phase "Committing and pushing"
    run git add -A
    if git diff --cached --quiet; then
        echo "    ${LABEL}: nothing to commit"
    else
        check_staged_secrets
        run git commit -m "${MESSAGE}"
    fi

    local branch upstream
    branch=$(git symbolic-ref --quiet --short HEAD || true)
    # --verify --quiet: for an upstream that is configured but gone, rev-parse
    # otherwise fails and still prints "@{u}".
    upstream=$(git rev-parse --quiet --verify --abbrev-ref '@{u}' 2>/dev/null || true)
    if [[ "$DO_PUSH" != "true" ]]; then
        echo "    ${LABEL}: not pushing (-np)"
    elif [[ "$DO_OFFLINE" == "true" ]]; then
        echo "    ${LABEL}: not pushing (--offline)"
    elif [[ -z "$upstream" ]]; then
        echo "    ${LABEL}: no upstream configured for the current branch, skipping push"
    elif [[ "$(git config "branch.${branch}.merge")" != "refs/heads/${branch}" ]]; then
        # A plain git push refuses this by default, and pushing a task branch
        # into the branch it was started from is not for an autosave to decide.
        echo "    ${LABEL}: the upstream of '${branch}' is ${upstream}, a branch of another name; not pushing (push by hand if that is intended)"
    else
        run git push
    fi
}

do_refresh() {
    if [[ "$DO_REFRESH" == "true" ]]; then
        phase "Updating flake inputs"
        run nix flake update "${NIX_ARGS[@]}"
    fi
}

# Re-point SSH_AUTH_SOCK at a live ssh-agent when running inside an ssh/tmux
# session where the current socket may be stale (e.g. reconnected ssh forward).
# Best-effort: never fails the build — nix copy / git push over ssh will just
# fall back to whatever SSH_AUTH_SOCK was already set to.
do_resock() {
    if [[ "$DO_RESOCK" != "true" ]]; then
        return 0
    fi
    [[ -n "${SSH_CONNECTION:-}" || -n "${TMUX:-}" ]] || return 0

    # shellcheck disable=SC2016
    echo '    $ eval "$(resock)"'
    local export_line
    if export_line="$(resock)"; then
        eval "$export_line"
    fi
    return 0
}

do_rekey() {
    if [[ "$DO_REKEY" != "true" ]]; then
        return 0
    fi

    phase "Rekeying secrets for: $(selected_names)"

    local system i name
    system=$(nix eval --impure --raw --expr builtins.currentSystem "${NIX_ARGS[@]}")

    for i in "${SELECTED[@]}"; do
        name="${PROFILES[$i]}"
        echo "    Rekeying ${name}..."
        if [[ -t 0 ]]; then
            run nix run ".#agenix-rekey-homes.\"${name}\".${system}.rekey" "${NIX_ARGS[@]}"
        else
            # agenix-rekey asks what to do with a secret it cannot decrypt, and
            # reads end of input as "retry". Without a terminal, answer "n"
            # (abort) instead of retrying forever.
            run nix run ".#agenix-rekey-homes.\"${name}\".${system}.rekey" "${NIX_ARGS[@]}" \
                < <(while sleep 1; do echo n; done)
        fi
    done
}

do_build() {
    phase "Building: $(selected_names)"
    add_all
    mkdir -p "$ROOTS"

    local n i name
    for n in "${!SELECTED[@]}"; do
        i="${SELECTED[$n]}"
        name="${PROFILES[$i]}"
        echo "    Building ${name}..."
        run nix build ".#homeConfigurations.\"${name}\".activationPackage" \
            --out-link "${ROOTS}/${name}" "${NIX_ARGS[@]}"
        CLOSURES[n]=$(readlink "${ROOTS}/${name}")
        echo "    ${name}: ${CLOSURES[n]}"
    done

    build_system_profile
}

# A profile can come with a system profile: what its host needs in place as
# root before the profile is activated (flake output systemConfigs.HOST, built
# with System Manager or anything else that carries the installer the metadata
# names). It is only deployed from the host itself, together with that profile.
build_system_profile() {
    if target_index "$THISHOST" >/dev/null; then
        return 0
    fi
    local i installer=""
    for i in "${SELECTED[@]}"; do
        if [[ "${PROFILE_HOSTS[$i]}" != "$THISHOST" || -z "${PROFILE_INSTALLERS[$i]}" ]]; then
            continue
        fi
        if [[ -n "$installer" && "$installer" != "${PROFILE_INSTALLERS[$i]}" ]]; then
            die "the profiles of ${THISHOST} name different system profile installers: ${installer}, ${PROFILE_INSTALLERS[$i]}"
        fi
        installer="${PROFILE_INSTALLERS[$i]}"
    done
    if [[ -z "$installer" ]]; then
        return 0
    fi
    echo "    Building the system profile of ${THISHOST}..."
    run nix build ".#systemConfigs.\"${THISHOST}\"" \
        --out-link "${ROOTS}/system-${THISHOST}" "${NIX_ARGS[@]}"
    SYSTEM_PROFILE=$(readlink "${ROOTS}/system-${THISHOST}")
    SYSTEM_INSTALLER="${SYSTEM_PROFILE}/${installer}"
    echo "    system profile: ${SYSTEM_PROFILE}"
}

# Remote copies enforce require-sigs on the target, and paths built here carry
# no signature the target trusts. Sign the closure with the key the flake names
# for its profile (the target lists the public half in trusted-public-keys),
# then copy. NARs travel uncompressed; ssh compression helps on slow links.
copy_closure() {
    local n="$1" addr="$2"
    local name="${PROFILES[${SELECTED[$n]}]}" closure="${CLOSURES[$n]}"
    local copy_args=()

    if [[ "$DO_CHECK_SIGS" != "true" ]]; then
        copy_args+=(--no-check-sigs)
    elif [[ -n "${SIGNING_KEYS[n]:-}" ]]; then
        echo "    Signing the closure of ${name}..."
        run nix store sign --key-file "${SIGNING_KEYS[n]}" --recursive "$closure"
    fi

    echo "    Copying ${name} to ${addr}..."
    run nix copy "${copy_args[@]}" --to "ssh-ng://${addr}?compress=true" "$closure"
}

# The installer says whether its profile is in place: --check exits 0 and
# prints "ready", or anything else when --apply has to run as root. Another
# exit status is a refusal, and stops the run here with what it printed.
apply_system_profile() {
    local state status
    echo "    Checking the system profile of ${THISHOST}..."
    show "$SYSTEM_INSTALLER" --check
    state=$("$SYSTEM_INSTALLER" --check) || {
        status=$?
        echo "Error: the installer of the system profile refuses (exit ${status})${state:+: ${state}}" >&2
        exit "$status"
    }
    if [[ "$state" == "ready" ]]; then
        echo "    system profile: already in place"
    else
        echo "    system profile: ${state}, applying as root..."
        run sudo -H "$SYSTEM_INSTALLER" --apply
    fi
}

activate_profile() {
    local n="$1"
    local i="${SELECTED[$n]}"
    local name="${PROFILES[$i]}" owner="${PROFILE_USERS[$i]}" closure="${CLOSURES[$n]}"
    local t login as_owner=() session=() shown=()

    if t=$(target_index "${PROFILE_HOSTS[$i]}"); then
        login="${TARGET_LOGINS[$t]}"
        # A terminal lets sudo on the target ask for a password; without one,
        # ssh must not wait for input at all.
        if [[ -t 0 ]]; then
            session=(ssh -t "${TARGET_ADDRS[$t]}")
        else
            session=(ssh -T -n -o BatchMode=yes "${TARGET_ADDRS[$t]}")
        fi
    else
        # The machine's own id: one from the store cannot ask the host's
        # directory services for the name of an account that is not in
        # /etc/passwd.
        login="$(PATH="$CALLER_PATH" id -un)"
    fi
    if [[ "$owner" != "$login" ]]; then
        as_owner=(sudo -H -u "$owner")
    fi

    # The script in ACTIVATE is shown by its name, not printed in full.
    # shellcheck disable=SC2016
    shown=("${session[@]}" "${as_owner[@]}" sh -c '"$ACTIVATE"' activate "$closure")
    echo "    Activating ${name} as ${owner}..."
    echo "    \$ ${shown[*]}"
    if [[ ${#session[@]} -gt 0 ]]; then
        "${session[@]}" "$(quote "${as_owner[@]}" sh -c "$ACTIVATE" activate "$closure")"
    else
        PATH="$CALLER_PATH" "${as_owner[@]}" sh -c "$ACTIVATE" activate "$closure"
    fi
}

do_switch() {
    if [[ "$DO_SWITCH" != "true" ]]; then
        return 0
    fi

    phase "Switching: $(selected_names)"

    # Everything is in place on every host before the first activation.
    local n t
    for n in "${!SELECTED[@]}"; do
        if t=$(target_index "${PROFILE_HOSTS[${SELECTED[$n]}]}"); then
            copy_closure "$n" "${TARGET_ADDRS[$t]}"
        fi
    done
    if [[ -n "$SYSTEM_PROFILE" ]]; then
        apply_system_profile
    fi

    for n in "${!SELECTED[@]}"; do
        activate_profile "$n"
    done
}

main() {
    parse_args "$@"

    [[ "$(id -u)" != "0" ]] || die "run setup as the owner of the checkout, not as root; it calls sudo itself where needed"
    [[ -f "${FLAKE_DIR}/flake.nix" ]] || die "no flake.nix in ${FLAKE_DIR}; run setup in the checkout of the configuration flake or name it with --flake-dir"
    FLAKE_DIR="$(CDPATH='' cd -- "$FLAKE_DIR" && pwd -P)"
    LABEL="$(basename -- "$FLAKE_DIR")"
    cd -- "$FLAKE_DIR"
    check_no_conflicts

    if [[ "$DO_LIST" == "true" ]]; then
        list_profiles
        exit 0
    fi

    if [[ "$VERBOSE" == "true" ]]; then
        set -x
    fi

    trap report_failure EXIT

    do_resock
    resolve_targets
    do_git_sync
    load_profiles
    select_profiles
    check_signing_keys

    do_refresh
    do_rekey
    do_build
    do_switch
    commit_and_push

    if [[ "$DO_SWITCH" == "true" ]]; then
        echo "==> Done!"
    else
        echo "==> Done! Built only: nothing was activated (-s activates)."
    fi
}

main "$@"
