#!/usr/bin/env bash
# resock: probe for a working ssh-agent socket and print a shell-evalable
# `export SSH_AUTH_SOCK=...` line.
#
# Typical use (via `eval` so the parent shell picks up the change):
#
#   eval "$(resock)"                # keep-if-alive, verbose
#   eval "$(resock --quiet)"        # keep-if-alive, silent (for scripts)
#   eval "$(resock --force)"        # rescan even if current socket works
#   eval "$(resock --clean-dead)"   # also remove refused OpenSSH agent sockets
#
# Probe order on mismatch:
#   1. Owned forwarded sockets (/tmp/ssh-*/agent.*, ~/.ssh/agent/*,
#      /tmp/et_forward_sock_*/sock), newest first.
#   2. Local agents ($XDG_RUNTIME_DIR/gcr/ssh, $XDG_RUNTIME_DIR/ssh-agent).
#
# The key design point: if the *current* $SSH_AUTH_SOCK is alive, we keep it.
# Picking any-working-candidate without that check was the old behavior and
# it silently replaced working forwarded sockets with whatever responded
# first (often gcr, which answers `ssh-add -l` with a different key set).
#
# Exit codes:
#   0 — found (or kept) a working agent; the export line is on stdout.
#   1 — no working agent found; nothing on stdout.
#   2 — usage error.

set -u

force=false
clean_dead=false
quiet=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --force)      force=true;      shift ;;
        --clean-dead) clean_dead=true; shift ;;
        --quiet|-q)   quiet=true;      shift ;;
        -h|--help)
            sed -n '2,/^$/{/^#/{s/^# \?//p}}' "$0"
            exit 0
            ;;
        *)
            printf 'resock: unknown flag: %s\n' "$1" >&2
            exit 2
            ;;
    esac
done

log() {
    [[ "$quiet" == true ]] || printf 'resock: %s\n' "$*" >&2
}

probe() {
    local s="$1" output rc
    [[ -S "$s" ]] || return 1
    if output=$(LC_ALL=C SSH_AUTH_SOCK="$s" timeout 1 ssh-add -l 2>&1); then
        return 0
    else
        rc=$?
    fi
    # ssh-add uses status 1 both for an empty list and for agent errors.
    case "$rc:$output" in
        '1:The agent has no identities.') return 0 ;;
        '2:Error connecting to agent: Connection refused') return 2 ;;
        *) return 1 ;;
    esac
}

old_sock="${SSH_AUTH_SOCK:-}"

if [[ "$force" != true && -n "$old_sock" ]] && probe "$old_sock"; then
    log "keeping current SSH_AUTH_SOCK -> $old_sock"
    printf 'export SSH_AUTH_SOCK=%q\n' "$old_sock"
    exit 0
fi

runtime_dir="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
declare -a candidates=()

while IFS= read -r sock; do
    [[ -S "$sock" && -O "$sock" ]] && candidates+=("$sock")
done < <(ls -td -- /tmp/ssh-*/agent.* "$HOME"/.ssh/agent/* /tmp/et_forward_sock_*/sock 2>/dev/null || true)

for sock in "$runtime_dir/gcr/ssh" "$runtime_dir/ssh-agent"; do
    [[ -S "$sock" ]] && candidates+=("$sock")
done

log "probing ${#candidates[@]} candidate socket(s) (was: ${old_sock:-<unset>})"
for sock in "${candidates[@]}"; do
    if probe "$sock"; then
        log "alive: $sock"
        printf 'export SSH_AUTH_SOCK=%q\n' "$sock"
        exit 0
    else
        probe_status=$?
    fi
    log "unusable: $sock"
    if [[ "$clean_dead" == true && "$probe_status" -eq 2 && -S "$sock" && -O "$sock" && ! -L "$sock" ]]; then
        case "$sock" in
            /tmp/ssh-*/agent.*|"$HOME"/.ssh/agent/*) rm -f -- "$sock" ;;
        esac
    fi
done

log "no working ssh-agent found (was ${old_sock:-<unset>})"
exit 1
