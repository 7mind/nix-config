# Build and deploy systems or Home Manager profiles from a configuration
# flake. README.md beside this file says which flake outputs it reads.
#
# The git, nix, ssh and sudo commands that change something are printed before
# they run, and what any command prints reaches the terminal as it is: nothing
# is captured, summarised or withheld. Lookups (nix eval of the flake's
# metadata, git rev-parse and the like) are not printed.
#
# default.nix packages this text: bash with errexit, nounset and pipefail, and
# coreutils, grep, sed, git and resock on PATH ahead of the caller's. nix, ssh,
# sudo and hostname are the caller's own. Names between @ signs are
# replaced there, each by one shell word.

usage() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS] [HOST...]

Build and deploy the standalone Home Manager profiles of a configuration flake.
Use --system for NixOS or nix-darwin, or --hm-only for your persistent profile.

By default all profiles of a selected HOST are built, one per Unix account.
If no HOST is specified, builds the current
host (${THISHOST}). In --system or --hm-only mode, +GROUP expands to hosts
of the current platform (the Home Manager group is the invoking username).

Options:
  --flake-dir DIR   The checkout of the configuration flake (default:
                    \$NIX_CONFIG_FLAKE_DIR, else the current directory)
  --system          Build NixOS or nix-darwin systems instead of profiles
  --hm-only         Build only your Home Manager profile using switchPackage;
                    incompatible with --boot and --rekey
  -s, --switch      Activate after building (profiles run as their Unix accounts)
  -b, --boot        Stage Linux systems for next boot; build only on Darwin
  --switch-package  Build the flake's switchPackage instead of activationPackage
                    (persistent Home Manager and secret refresh on integrated NixOS)
  -t, --target-host [USER@]ADDR
                    Deploy profiles at this ssh address (repeatable). The host
                    is asked for its hostname, which selects its profiles.
                    Builds stay here; -s copies the closures there (nix copy)
                    and activates them over ssh.
  --host-override HOST=[USER@]ADDR
                    Route the selected remote HOST to this address for -s
                    (repeatable); refuse if it reports a different hostname.
  --allow-short-host
                    Use the host's short name when no deploy address is set.
  -u, --user NAME   Select only the profiles of this Unix account (repeatable)
  -k, --rekey       Rekey age secrets before building (requires a master identity)
  --rekey-with PROGRAM
                    With --system, delegate -k to this checkout's policy.
  --sign-with-sudo NIX FILE
                    Sign remote closures using a root-only key and system nix.
  --attic FILE      Use attic-push-closure and the host's inhibit marker FILE.
  -nc, --no-cache   Skip bulk Attic pushes, still inhibit installed build hooks.
  -r, --refresh     Update flake inputs before building
  -n, --no-git      Skip git sync, commit and push (the working tree is
                    still staged with git add: nix only sees what git knows)
  -np, --no-push    Sync and commit locally but skip git push
  -m, --message=MSG Custom git commit message (default: "autosave (<host> / <os>)")
  -l, --list        List known profiles or systems and exit
  -q, --query       Probe known hosts for running system, deploy time and uptime
  --build-on HOST   Restrict builds to this configured builder (repeatable).
                    Local builds are disabled unless this host is selected.
  --offline         Pass --offline to nix (no network fetches); also skips
                    the upstream sync (fetch and rebase) and the push
  -nrs, --no-resock Skip SSH_AUTH_SOCK probing (keep whatever the shell set)
  -ncs, --no-check-sigs
                    Pass --no-check-sigs to nix copy and do not sign closures
                    (for a target that does not trust this host's signing key
                    but trusts the ssh account)
  -v, --verbose     Enable verbose output (set -x)
  -h, --help        Show this help message

Without -s or -b, built closures are kept as GC roots under ${STATE_DIR},
without changing the running system or its boot generation.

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
# Out-links of the builds keep the last built generation rooted.
STATE_DIR="${XDG_STATE_HOME:-${HOME}/.local/state}/nix-config"
ROOTS="$STATE_DIR/builds"
ORIGINAL_ARGS=("$@")

# Hosts whose nix.conf does not enable flakes yet can still run setup. The
# working tree is dirty until setup commits it at the end: no warning for that.
export NIX_CONFIG="${NIX_CONFIG:+${NIX_CONFIG}
}extra-experimental-features = nix-command flakes
warn-dirty = false"

HOSTS=()
USERS=()
# Requested --target-host addresses. The three TARGET arrays contain only
# identified targets, including selected --host-override entries.
DISCOVER_ADDRS=()
declare -A HOST_OVERRIDES=()
TARGET_ADDRS=()
TARGET_HOSTS=()
TARGET_LOGINS=()
MODE=profiles
DO_SWITCH=false
DO_BOOT=false
DO_QUERY=false
ALLOW_SHORT_HOST=false
DO_REKEY=false
REKEY_WITH=""
SIGNING_NIX=""
SYSTEM_SIGNING_KEY=""
ATTIC_FILE=""
ATTIC_LEASE_FD=""
ATTIC_LOCK_CONFLICT=75
DO_CACHE_PUSH=true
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
BUILDERS=()
BUILD_ARGS=()
PROFILE_OUTPUT=activationPackage
PROFILE_COMMAND=(activate)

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
# homeMeta as lines of PROFILE<TAB>USER<TAB>HOST<TAB>PLATFORM<TAB>INSTALLER,
# and a profile's signing key as SECRET_KEY_FILE<TAB>PUBLIC_KEY.
# shellcheck disable=SC2016
META_LINES=@metaLines@
# shellcheck disable=SC2016
SIGNING_KEY_LINE=@signingKeyLine@

# Runs as the owner of a profile, on the host of the profile. Takes the closure,
# the relative activation program, and its arguments.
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
program=$1/$2
shift 2
exec "$program" "$@"'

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
    if ! release_attic && [[ $status -eq 0 ]]; then status=1; fi
    if [[ -n "$QUERY_DIR" ]]; then rm -rf -- "$QUERY_DIR"; fi
    if [[ $status -ne 0 ]]; then
        echo "==> Failed (exit ${status}) during: ${PHASE}" >&2
    fi
    exit "$status"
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

add_host_override() {
    local spec="$1" host addr
    host=${spec%%=*}
    addr=${spec#*=}
    [[ "$spec" == *=* && "$host" =~ ^[[:alnum:]_][[:alnum:]_.-]*$ && -n "$addr" && "$addr" != -* ]] \
        || die "--host-override expects HOST=[USER@]ADDR"
    HOST_OVERRIDES["$host"]="$addr"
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
            --system)
                MODE=system
                shift
                ;;
            --hm-only)
                MODE=hm
                shift
                ;;
            -s|--switch)
                DO_SWITCH=true
                shift
                ;;
            -b|--boot)
                DO_BOOT=true
                shift
                ;;
            --switch-package)
                PROFILE_OUTPUT=switchPackage
                PROFILE_COMMAND=(bin/switch-home /etc/smind/home-manager /etc/NIXOS)
                shift
                ;;
            -t|--target-host)
                [[ $# -ge 2 && -n "$2" && "$2" != -* ]] || die "--target-host expects [USER@]ADDR"
                DISCOVER_ADDRS+=("$2")
                shift 2
                ;;
            --target-host=*)
                [[ -n "${1#*=}" && "${1#*=}" != -* ]] || die "--target-host expects [USER@]ADDR"
                DISCOVER_ADDRS+=("${1#*=}")
                shift
                ;;
            --host-override)
                [[ $# -ge 2 ]] || die "--host-override expects HOST=[USER@]ADDR"
                add_host_override "$2"
                shift 2
                ;;
            --host-override=*)
                add_host_override "${1#*=}"
                shift
                ;;
            --allow-short-host)
                ALLOW_SHORT_HOST=true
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
            --rekey-with)
                [[ $# -ge 2 && ( "$2" == /* || "$2" == ./* ) ]] || die "--rekey-with expects an absolute or checkout-relative program path"
                REKEY_WITH="$2"
                shift 2
                ;;
            --sign-with-sudo)
                [[ $# -ge 3 && "$2" == /* && "$3" == /* ]] || die "--sign-with-sudo expects absolute paths to nix and the key file"
                SIGNING_NIX="$2"
                SYSTEM_SIGNING_KEY="$3"
                shift 3
                ;;
            --attic)
                [[ $# -ge 2 && "$2" == /* ]] || die "--attic expects an absolute path for the inhibit marker"
                ATTIC_FILE="$2"
                shift 2
                ;;
            -nc|--no-cache)
                DO_CACHE_PUSH=false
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
            -q|--query)
                DO_QUERY=true
                shift
                ;;
            --build-on)
                [[ $# -ge 2 && -n "$2" && "$2" != -* ]] || die "--build-on expects a host name"
                BUILDERS+=("$2")
                shift 2
                ;;
            --build-on=*)
                [[ -n "${1#*=}" && "${1#*=}" != -* ]] || die "--build-on expects a host name"
                BUILDERS+=("${1#*=}")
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
            '') die "host name must not be empty" ;;
            *)
                if ! contains "$1" "${HOSTS[@]}"; then
                    HOSTS+=("$1")
                fi
                shift
                ;;
        esac
    done

    [[ "$DO_SWITCH" != true || "$DO_BOOT" != true ]] || die "--switch and --boot are mutually exclusive"
    case "$MODE" in
        system)
            [[ ${#USERS[@]} -eq 0 && "$PROFILE_OUTPUT" == activationPackage ]] || die "--system is incompatible with --user and --switch-package"
            [[ ${#DISCOVER_ADDRS[@]} -eq 0 ]] || die "--system needs a host name and --host-override rather than --target-host"
            ROOTS="$STATE_DIR/system-builds"
            ;;
        hm)
            [[ "$DO_BOOT" != true && "$DO_REKEY" != true && ${#USERS[@]} -eq 0 ]] || die "--hm-only is incompatible with --boot/--rekey/--user"
            USERS=("$(PATH="$CALLER_PATH" id -un)")
            PROFILE_OUTPUT=switchPackage
            PROFILE_COMMAND=(bin/switch-home /etc/smind/home-manager /etc/NIXOS)
            ROOTS="$STATE_DIR/home-builds"
            ;;
        profiles)
            [[ "$DO_BOOT" != true && "$DO_QUERY" != true ]] || die "--boot requires --system; --query requires --system or --hm-only"
            ;;
    esac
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
    local lines name user host platform installer
    lines=$(nix eval --raw ".#homeMeta" --apply "$META_LINES" "${NIX_ARGS[@]}")
    while IFS=$'\t' read -r name user host platform installer; do
        [[ -n "$name" ]] || continue
        [[ "$host" =~ ^[[:alnum:]_][[:alnum:]_.-]*$ ]] || die "invalid hostname '$host' in homeMeta for '$name'"
        if [[ "$MODE" == hm ]]; then
            [[ "$user" == "${USERS[0]}" ]] || continue
            [[ -z "${HOST_PLATFORM[$host]:-}" ]] || die "Ambiguous standalone Home Manager exports for the same host '$host'"
        fi
        if ! contains "$host" "${INVENTORY[@]}"; then INVENTORY+=("$host"); fi
        HOST_PLATFORM["$host"]="$platform"
        HOST_GROUP["$host"]="$user"
        HOST_FQN["$host"]=""
        PROFILES+=("$name")
        PROFILE_USERS+=("$user")
        PROFILE_HOSTS+=("$host")
        PROFILE_INSTALLERS+=("$installer")
    done <<< "$lines"
}

load_inventory() {
    if [[ "$MODE" == system ]]; then load_systems; else load_profiles; fi
}

list_profiles() {
    echo "Known profiles:"
    printf "  %-36s %-18s %s\n" "HOST" "USER" "PROFILE"
    printf "  %-36s %-18s %s\n" "----" "----" "-------"
    local i
    for i in "${!PROFILES[@]}"; do
        printf "  %-36s %-18s %s\n" "${PROFILE_HOSTS[$i]}" "${PROFILE_USERS[$i]}" "${PROFILES[$i]}"
    done | sort
}

# An address is a route. The selected profiles belong to the hostname of
# the machine itself, not to the address of an SSH service.
identify_target() {
    local addr="$1" expected="$2" report host login
    local identify='hostname -s && id -un' probe_opts=()
    if [[ -n "$expected" && ! -t 0 ]]; then probe_opts=(-T -n -o BatchMode=yes); fi
    phase "Asking ${addr} which host it is"
    show ssh "${probe_opts[@]}" "$addr" "$identify"
    # shellcheck disable=SC2029  # a fixed command for the remote shell
    report=$(ssh "${probe_opts[@]}" "$addr" "$identify" | tail -n 2)
    host=$(sed -n 1p <<< "$report")
    login=$(sed -n 2p <<< "$report")
    [[ -n "$host" && -n "$login" ]] || die "unexpected answer from ${addr}: ${report}"
    [[ -z "$expected" || "$host" == "$expected" ]] || die "expected host '$expected', but $addr reports '$host'"
    if [[ "$MODE" == system && "${HOST_PLATFORM[$host]}" == linux && "$login" != root ]]; then
        die "system deployment of '$host' requires root SSH, but '$addr' logged in as '$login'"
    fi
    if contains "$host" "${TARGET_HOSTS[@]}"; then
        die "two target addresses lead to the same host '${host}'"
    fi
    echo "    ${addr} is ${host}, logged in as ${login}"
    TARGET_ADDRS+=("$addr")
    TARGET_HOSTS+=("$host")
    TARGET_LOGINS+=("$login")
    if ! contains "$host" "${HOSTS[@]}"; then
        HOSTS+=("$host")
    fi
}

resolve_targets() {
    local addr
    for addr in "${DISCOVER_ADDRS[@]}"; do
        identify_target "$addr" ""
    done
    if [[ ${#HOSTS[@]} -eq 0 ]]; then
        HOSTS=("$THISHOST")
    fi
}

validate_host_selection() {
    local host
    for host in "${!HOST_OVERRIDES[@]}"; do
        contains "$host" "${INVENTORY[@]}" || die "--host-override for unknown host '$host'"
        if ! contains "$host" "${HOSTS[@]}"; then
            echo "    Warning: ignoring --host-override for unselected host '$host'" >&2
        fi
    done
    for host in "${HOSTS[@]}"; do
        if ! contains "$host" "${INVENTORY[@]}"; then
            echo "Error: Unknown host '$host'" >&2
            echo "Use --list to see known hosts." >&2
            exit 1
        fi
    done
}

resolve_deploy_targets() {
    [[ "$DO_SWITCH" == true || "$DO_BOOT" == true ]] || return 0
    local host addr
    for host in "${HOSTS[@]}"; do
        if [[ "$host" == "$THISHOST" || ( "$DO_BOOT" == true && "${HOST_PLATFORM[$host]}" == darwin ) ]]; then
            continue
        fi
        if target_index "$host" >/dev/null; then
            [[ -z "${HOST_OVERRIDES[$host]:-}" ]] || die "two target addresses lead to the same host '$host'"
            continue
        fi
        addr=${HOST_OVERRIDES[$host]:-${HOST_FQN[$host]}}
        if [[ -z "$addr" && "$ALLOW_SHORT_HOST" == true ]]; then
            echo "    Warning: using short host name for '$host'"
            addr=$host
        fi
        if [[ -z "$addr" ]]; then
            if [[ "$MODE" == profiles ]]; then continue; fi
            die "Host '$host' has no deploy address; use --host-override or --allow-short-host"
        fi
        [[ "$addr" != -* && "$addr" != *[[:space:]]* ]] || die "invalid SSH address for '$host'"
        if [[ "$addr" != *@* ]]; then
            if [[ "$MODE" == system && "${HOST_PLATFORM[$host]}" == linux ]]; then
                addr="root@$addr"
            elif [[ "$MODE" == hm ]]; then
                addr="${USERS[0]}@$addr"
            fi
        fi
        identify_target "$addr" "$host"
    done
}

select_profiles() {
    PHASE="Selecting the profiles of: ${HOSTS[*]}"
    local host user i found
    for host in "${HOSTS[@]}"; do
        if [[ "$DO_SWITCH" == "true" && "$host" != "$THISHOST" ]] && ! target_index "$host" >/dev/null; then
            echo "Error: Host '$host' is not this machine (${THISHOST}), refusing to activate its profiles here" >&2
            echo "Use --host-override '$host=[USER@]ADDR' or --target-host [USER@]ADDR to deploy it over ssh." >&2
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
    if [[ "$MODE" == system ]]; then echo "${HOSTS[*]}"; return; fi
    local i names=()
    for i in "${SELECTED[@]}"; do
        names+=("${PROFILES[$i]}")
    done
    echo "${names[*]}"
}

check_key_location() {
    local file="$1" canonical
    [[ "$file" == /* ]] || die "signing key must be an absolute path: $file"
    canonical=$(realpath -m -- "$file")
    [[ "$file" != "$FLAKE_DIR" && "$file" != "$FLAKE_DIR"/* && "$canonical" != "$FLAKE_DIR" && "$canonical" != "$FLAKE_DIR"/* ]] \
        || die "signing key $file is inside the checkout, where the autosave could commit it"
}

# Before anything is built: this machine holds the key that the flake names for
# every profile about to be copied, so a missing or wrong key does not surface
# after the builds, as a copy the target rejects.
check_signing_keys() {
    if [[ "$DO_SWITCH" != "true" || "$DO_CHECK_SIGS" != "true" || ${#TARGET_HOSTS[@]} -eq 0 || -n "$SYSTEM_SIGNING_KEY" ]]; then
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
        check_key_location "$file"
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
    add_all
    if [[ "$MODE" == system && -n "$REKEY_WITH" ]]; then
        [[ -x "$REKEY_WITH" ]] || die "rekey policy is not executable: $REKEY_WITH"
        run "$REKEY_WITH" "${NIX_ARGS[@]}" -- "${HOSTS[@]}"
        return
    fi

    local system i name
    system=$(nix eval --impure --raw --expr builtins.currentSystem "${NIX_ARGS[@]}")
    if [[ "$MODE" == system ]]; then
        for name in "${HOSTS[@]}"; do
            run_rekey_app ".#agenix-rekey-hosts.\"${name}\".${system}.rekey"
        done
    else
        for i in "${SELECTED[@]}"; do
            name="${PROFILES[$i]}"
            run_rekey_app ".#agenix-rekey-homes.\"${name}\".${system}.rekey"
        done
    fi
}

run_rekey_app() {
    local app="$1"
    if [[ -t 0 ]]; then
        run nix run "$app" "${NIX_ARGS[@]}"
    else
        # agenix-rekey takes end of input for "retry". Answer "n" instead.
        run nix run "$app" "${NIX_ARGS[@]}" < <(while sleep 1; do echo n; done)
    fi
}

configured_builders() {
    local configured file
    configured=$(nix config show builders "${NIX_ARGS[@]}") || return
    if [[ "$configured" == @* ]]; then
        file=${configured#@}
        [[ -r "$file" ]] || die "configured builders file '$file' is not readable"
        configured=$(< "$file")
    fi
    printf '%s\n' "$configured" | tr ';' '\n'
}

configure_builders() {
    [[ ${#BUILDERS[@]} -gt 0 ]] || return 0
    phase "Restricting builds to: ${BUILDERS[*]}"

    local configured fqdn row uri host choice match selected_config
    configured=$(configured_builders)
    fqdn=$(hostname -f 2>/dev/null || hostname)
    local -a specs=() hosts=() selected=()
    while IFS= read -r row; do
        row=${row#"${row%%[![:space:]]*}"}
        [[ -n "$row" && "$row" != \#* ]] || continue
        read -r uri _ <<< "$row"
        host=${uri#*://}
        host=${host#*@}
        host=${host%%/*}
        hosts+=("${host%%:*}")
        specs+=("$row")
    done <<< "$configured"

    local allow_local=false i
    for choice in "${BUILDERS[@]}"; do
        if [[ "$choice" == "$THISHOST" || "$choice" == "$fqdn" ]]; then
            allow_local=true
            continue
        fi
        match=""
        for i in "${!hosts[@]}"; do
            host=${hosts[$i]}
            if [[ "$choice" == "$host" || ( "$choice" != *.* && "$choice" == "${host%%.*}" ) ]]; then
                [[ -z "$match" || "$match" == "$host" ]] || die "--build-on '$choice' is ambiguous; use a fully qualified builder name"
                match=$host
                if ! contains "${specs[$i]}" "${selected[@]}"; then
                    selected+=("${specs[$i]}")
                fi
            fi
        done
        [[ -n "$match" ]] || die "--build-on '$choice' is not a configured builder on this machine (remote builders: ${hosts[*]})"
    done

    selected_config=$(IFS=';'; printf '%s' "${selected[*]}")
    BUILD_ARGS=(--builders "$selected_config")
    if [[ "$allow_local" != "true" ]]; then
        BUILD_ARGS+=(--max-jobs 0)
    fi
}

build_closure() {
    local n="$1" name="$2" attr="$3" out="$ROOTS/$4"
    echo "    Building ${name}..."
    run nix build "$attr" --out-link "$out" "${BUILD_ARGS[@]}" "${NIX_ARGS[@]}"
    CLOSURES[n]=$(readlink "$out")
    echo "    ${name}: ${CLOSURES[n]}"
}

do_build() {
    local kind=Building n i name host out_name
    if [[ "$MODE" == hm ]]; then kind="Building Home Manager"; fi
    phase "$kind: $(selected_names)"
    add_all
    mkdir -p "$ROOTS"

    if [[ "$MODE" == system ]]; then
        for n in "${!HOSTS[@]}"; do
            host=${HOSTS[$n]}
            build_closure "$n" "$host" "$(system_build_attr "$host")" "$host"
        done
        return
    fi
    for n in "${!SELECTED[@]}"; do
        i="${SELECTED[$n]}"
        name="${PROFILES[$i]}"
        out_name=$name
        if [[ "$MODE" == hm ]]; then out_name=${PROFILE_HOSTS[$i]}; fi
        build_closure "$n" "$name" ".#homeConfigurations.\"${name}\".${PROFILE_OUTPUT}" "$out_name"
    done
    build_system_profile
}

attic_owns_marker() {
    [[ ! -L "$ATTIC_FILE" && "$ATTIC_FILE" -ef "${ATTIC_FILE}.setup-lock" ]]
}

inhibit_attic() {
    [[ -n "$ATTIC_FILE" && -d "$(dirname -- "$ATTIC_FILE")" ]] || return 0
    phase "Inhibiting Attic per-build pushes"
    local lease="${ATTIC_FILE}.setup-lock"
    if [[ ! -e "$lease" && ! -L "$lease" ]]; then
        (umask 0002; set -o noclobber; : > "$lease") 2>/dev/null || true
    fi
    [[ -f "$lease" && ! -L "$lease" ]] || die "cannot use Attic setup lock: $lease"
    exec {ATTIC_LEASE_FD}< "$lease"
    flock -s "$ATTIC_LEASE_FD" || die "cannot acquire Attic setup lock: $lease"
    # The hook tests for a regular file. A hard link identifies our marker
    # without claiming an older or externally managed marker at the same path.
    if ! attic_owns_marker && ! ln -T -- "$lease" "$ATTIC_FILE" 2>/dev/null && ! attic_owns_marker; then
        die "cannot claim Attic inhibit marker (already exists or is inaccessible): $ATTIC_FILE"
    fi
}

push_attic() {
    if [[ -z "$ATTIC_FILE" || "$DO_CACHE_PUSH" != true || "$DO_OFFLINE" == true ]]; then return 0; fi
    command -v attic-push-closure >/dev/null || return 0
    local closures=("${CLOSURES[@]}")
    if [[ -n "$SYSTEM_PROFILE" ]]; then closures+=("$SYSTEM_PROFILE"); fi
    phase "Pushing ${#closures[@]} closure(s) to Attic"
    run attic-push-closure "${closures[@]}" || echo "    Warning: Attic push failed (non-fatal)" >&2
}

release_attic() {
    [[ -n "$ATTIC_LEASE_FD" ]] || return 0
    local status=0
    if ! flock -u "$ATTIC_LEASE_FD"; then
        status=1
    elif flock -nx -E "$ATTIC_LOCK_CONFLICT" "$ATTIC_LEASE_FD"; then
        if attic_owns_marker; then rm -f -- "$ATTIC_FILE" || status=1; fi
    elif [[ $? -ne "$ATTIC_LOCK_CONFLICT" ]]; then
        status=1
    fi
    exec {ATTIC_LEASE_FD}<&-
    ATTIC_LEASE_FD=""
    if [[ $status -ne 0 ]]; then
        echo "Error: could not release Attic inhibit marker: $ATTIC_FILE" >&2
    fi
    return "$status"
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
        --out-link "${ROOTS}/system-${THISHOST}" "${BUILD_ARGS[@]}" "${NIX_ARGS[@]}"
    SYSTEM_PROFILE=$(readlink "${ROOTS}/system-${THISHOST}")
    SYSTEM_INSTALLER="${SYSTEM_PROFILE}/${installer}"
    echo "    system profile: ${SYSTEM_PROFILE}"
}

# Remote copies enforce require-sigs on the target, and paths built here carry
# no signature the target trusts. Sign before copying: the checkout can name
# a system root key or a validated key for a standalone profile.
copy_built_closure() {
    local addr="$1" name="$2" closure="$3" key="$4" copy_args=()
    if [[ "$DO_CHECK_SIGS" != "true" ]]; then
        copy_args+=(--no-check-sigs)
    elif [[ -n "$SYSTEM_SIGNING_KEY" ]]; then
        if [[ -e "$SYSTEM_SIGNING_KEY" ]]; then
            run sudo "$SIGNING_NIX" store sign --key-file "$SYSTEM_SIGNING_KEY" --recursive "$closure"
        else
            echo "    Warning: signing key $SYSTEM_SIGNING_KEY not found; the target must already trust the closure." >&2
        fi
    elif [[ -n "$key" ]]; then
        echo "    Signing the closure of ${name}..."
        run nix store sign --key-file "$key" --recursive "$closure"
    fi

    echo "    Copying ${name} to ${addr}..."
    run nix copy "${copy_args[@]}" --to "ssh-ng://${addr}?compress=true" "$closure"
}

copy_closure() {
    local n="$1" addr="$2"
    copy_built_closure "$addr" "${PROFILES[${SELECTED[$n]}]}" "${CLOSURES[$n]}" "${SIGNING_KEYS[n]:-}"
}

configure_session() {
    if [[ -t 0 ]]; then
        TARGET_SESSION=(ssh -t)
    else
        TARGET_SESSION=(ssh -T -n -o BatchMode=yes)
    fi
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
        if [[ ! -t 0 && "$PROFILE_OUTPUT" == switchPackage ]]; then
            echo "    Noninteractive remote HM activation: any target secret refresh requires existing noninteractive sudo authorization." >&2
        fi
        configure_session
        session=("${TARGET_SESSION[@]}" "${TARGET_ADDRS[$t]}")
    else
        # The machine's own id: one from the store cannot ask the host's
        # directory services for the name of an account that is not in
        # /etc/passwd.
        login="$(PATH="$CALLER_PATH" id -un)"
    fi
    if [[ "$owner" != "$login" ]]; then
        as_owner=(sudo -H -u "$owner")
    fi

    local -a arguments=(activate "$closure" "${PROFILE_COMMAND[@]}")
    # The script in ACTIVATE is shown by its name, not printed in full.
    # shellcheck disable=SC2016
    shown=("${session[@]}" "${as_owner[@]}" sh -c '"$ACTIVATE"' "${arguments[@]}")
    echo "    Activating ${name} as ${owner}..."
    echo "    \$ ${shown[*]}"
    if [[ ${#session[@]} -gt 0 ]]; then
        "${session[@]}" "$(quote "${as_owner[@]}" sh -c "$ACTIVATE" "${arguments[@]}")"
    else
        PATH="$CALLER_PATH" "${as_owner[@]}" sh -c "$ACTIVATE" "${arguments[@]}"
    fi
}

do_switch() {
    [[ "$DO_SWITCH" == true || "$DO_BOOT" == true ]] || return 0
    if [[ "$MODE" == system ]]; then deploy_systems; return; fi

    if [[ "$MODE" == hm ]]; then
        phase "Switching Home Manager: $(selected_names)"
    else
        phase "Switching: $(selected_names)"
    fi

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
    if [[ -n "$SYSTEM_SIGNING_KEY" ]]; then check_key_location "$SYSTEM_SIGNING_KEY"; fi
    check_no_conflicts

    if [[ "$VERBOSE" == "true" ]]; then set -x; fi

    trap report_failure EXIT
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM
    if [[ "$DO_LIST" == true || "$DO_QUERY" == true ]]; then
        load_inventory
        if [[ "$DO_LIST" == true ]]; then
            if [[ "$MODE" == system ]]; then list_systems; else list_profiles; fi
        else
            query_systems
        fi
        return
    fi

    do_resock
    resolve_targets
    do_git_sync
    load_inventory
    if [[ "$MODE" != profiles ]]; then expand_host_groups; fi
    if [[ "$MODE" == system ]]; then
        PHASE="Selecting systems: ${HOSTS[*]}"
    else
        PHASE="Selecting the profiles of: ${HOSTS[*]}"
    fi
    validate_host_selection
    resolve_deploy_targets
    if [[ "$MODE" != system ]]; then select_profiles; fi
    configure_builders
    check_signing_keys

    do_refresh
    do_rekey
    inhibit_attic
    do_build
    push_attic
    release_attic
    do_switch
    commit_and_push

    if [[ "$DO_SWITCH" == true || "$DO_BOOT" == true ]]; then
        echo "==> Done!"
    else
        echo "==> Done! Built only: nothing was activated (-s activates)."
    fi
}

main "$@"
