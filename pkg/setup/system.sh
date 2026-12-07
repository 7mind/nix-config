# Host inventory, querying, and full-system deployment. The packaged setup
# provides the common checkout, builder, transport, and Git workflow.

# shellcheck disable=SC2016
HOST_LINES=@hostLines@
declare -A HOST_PLATFORM=() HOST_GROUP=() HOST_FQN=()
INVENTORY=()
SYSTEM_GENERATIONS=/nix/var/nix/profiles/system
QUERY_DIR=""

load_systems() {
    phase "Loading system host metadata"
    add_all
    local lines host platform group fqn
    lines=$(nix eval --raw .#hostMeta --apply "$HOST_LINES" "${NIX_ARGS[@]}")
    while IFS=$'\t' read -r host platform group fqn; do
        [[ -n "$host" ]] || continue
        [[ "$host" =~ ^[[:alnum:]_][[:alnum:]_.-]*$ ]] || die "invalid system hostname '$host' in hostMeta"
        case "$platform" in
            linux|darwin) ;;
            *) die "unknown platform '$platform' for '$host'" ;;
        esac
        INVENTORY+=("$host")
        HOST_PLATFORM["$host"]="$platform"
        HOST_GROUP["$host"]="$group"
        HOST_FQN["$host"]="$fqn"
    done <<< "$lines"
}

expand_host_groups() {
    local spec host platform group found requested=("${HOSTS[@]}")
    local host_os
    host_os=$(PATH="$CALLER_PATH" uname -s)
    platform=${host_os,,}
    HOSTS=()
    for spec in "${requested[@]}"; do
        if [[ "$spec" != +* ]]; then
            contains "$spec" "${HOSTS[@]}" || HOSTS+=("$spec")
            continue
        fi
        group=${spec:1}
        found=false
        for host in "${INVENTORY[@]}"; do
            if [[ "${HOST_GROUP[$host]}" == "$group" && "${HOST_PLATFORM[$host]}" == "$platform" ]]; then
                contains "$host" "${HOSTS[@]}" || HOSTS+=("$host")
                found=true
            fi
        done
        [[ "$found" == true ]] || die "no buildable hosts found in group '$group' for platform '$platform'"
    done
}

list_systems() {
    echo "Known hosts:"
    printf '  %-36s %-8s %-16s %s\n' HOST PLATFORM GROUP FQN
    local host
    for host in "${INVENTORY[@]}"; do
        printf '  %-36s %-8s %-16s %s\n' "$host" "${HOST_PLATFORM[$host]}" "${HOST_GROUP[$host]}" "${HOST_FQN[$host]:-(local)}"
    done
}

# Probe the version of the running closure but take the profile link mtime as
# the deploy time: store timestamps can be clamped to the reproducible epoch.
# shellcheck disable=SC2016
QUERY_PROBE='if [ ! -e /run/current-system ]; then printf "none\t-\t-\n"; exit 0; fi
v=$(cat /run/current-system/nixos-version 2>/dev/null || cat /run/current-system/darwin-version 2>/dev/null || basename "$(readlink /run/current-system)")
t=$(stat -c %y /nix/var/nix/profiles/system 2>/dev/null | cut -c1-19)
[ -n "$t" ] || t=$(stat -f "%Sm" -t "%Y-%m-%d %H:%M:%S" /nix/var/nix/profiles/system 2>/dev/null)
[ -n "$t" ] || t=$(stat -c %y /run/current-system 2>/dev/null | cut -c1-19)
[ -n "$t" ] || t=-
up=$(cut -d. -f1 /proc/uptime 2>/dev/null)
if [ -z "$up" ]; then
  b=$(sysctl -n kern.boottime 2>/dev/null | sed "s/[^0-9]*\([0-9]*\).*/\1/")
  [ -n "$b" ] && up=$(( $(date +%s) - b ))
fi
u=-
if [ -n "$up" ]; then
  d=$((up/86400)); h=$((up%86400/3600)); m=$((up%3600/60))
  if [ "$d" -gt 0 ]; then u="${d}d ${h}h"; elif [ "$h" -gt 0 ]; then u="${h}h ${m}m"; else u="${m}m"; fi
fi
printf "%s\t%s\t%s\n" "$v" "$t" "$u"'

query_host() {
    local host="$1" output="$2" addr row=""
    if [[ "$host" == "$THISHOST" ]]; then
        row=$(sh -c "$QUERY_PROBE" 2>/dev/null) || row=""
    else
        addr=${HOST_OVERRIDES[$host]:-${HOST_FQN[$host]:-$host}}
        if [[ "$MODE" == hm && "$addr" != *@* ]]; then
            addr="${USERS[0]}@$addr"
        fi
        # shellcheck disable=SC2029  # the fixed probe runs on the target
        row=$(ssh -T -n -o BatchMode=yes -o ConnectTimeout=5 "$addr" "$QUERY_PROBE" 2>/dev/null) || row=""
    fi
    printf '%s\n' "${row:-$'unreachable\t-\t-'}" > "$output"
}

query_systems() {
    local i host platform group fqn version when uptime
    QUERY_DIR=$(mktemp -d)
    for i in "${!INVENTORY[@]}"; do
        query_host "${INVENTORY[$i]}" "$QUERY_DIR/$i" &
    done
    wait
    echo "Known hosts:"
    printf '  %-25s %-8s %-14s %-25s %-28s %-20s %s\n' HOST PLATFORM GROUP FQN SYSTEM DEPLOYED UPTIME
    for i in "${!INVENTORY[@]}"; do
        host=${INVENTORY[$i]}
        platform=${HOST_PLATFORM[$host]}
        group=${HOST_GROUP[$host]}
        fqn=${HOST_FQN[$host]:-(local)}
        IFS=$'\t' read -r version when uptime < "$QUERY_DIR/$i"
        printf '  %-25s %-8s %-14s %-25s %-28s %-20s %s\n' "$host" "$platform" "$group" "$fqn" "$version" "$when" "$uptime"
    done
}

system_build_attr() {
    local host="$1"
    case "${HOST_PLATFORM[$host]}" in
        darwin) printf '.#darwinConfigurations."%s".system' "$host" ;;
        linux)  printf '.#nixosConfigurations."%s".config.system.build.toplevel' "$host" ;;
    esac
}

activate_system() {
    local host="$1" closure="$2" action="$3" idx
    local program=() set_profile=(nix-env -p "$SYSTEM_GENERATIONS" --set "$closure")
    local on_target=() elevate=()
    if idx=$(target_index "$host"); then
        on_target=("${TARGET_SESSION[@]}" "${TARGET_ADDRS[$idx]}")
    fi
    case "${HOST_PLATFORM[$host]}" in
        linux)
            if [[ ${#on_target[@]} -eq 0 ]]; then elevate=(sudo); fi
            program=("$closure/bin/switch-to-configuration" "$action")
            ;;
        darwin)
            elevate=(sudo -H)
            set_profile=(--preserve-env=PATH env "${set_profile[@]}")
            program=("$closure/sw/bin/darwin-rebuild" activate)
            ;;
    esac
    echo "    ${action}: ${host}"
    if [[ ${#on_target[@]} -ne 0 ]]; then
        run "${on_target[@]}" "$(quote "${elevate[@]}" "${set_profile[@]}")"
        run "${on_target[@]}" "$(quote "${elevate[@]}" "${program[@]}")"
    else
        run "${elevate[@]}" "${set_profile[@]}"
        run "${elevate[@]}" "${program[@]}"
    fi
}

deploy_systems() {
    local action=switch phase_name=Switching n host t
    if [[ "$DO_BOOT" == true ]]; then
        action=boot
        phase_name="Staging for next boot"
    fi
    phase "$phase_name: ${HOSTS[*]}"
    for n in "${!HOSTS[@]}"; do
        host=${HOSTS[$n]}
        if [[ "$action" == boot && "${HOST_PLATFORM[$host]}" == darwin ]]; then
            echo "    Skipping activation on Darwin host '$host' (--boot is Linux-only)."
        elif t=$(target_index "$host"); then
            copy_built_closure "${TARGET_ADDRS[$t]}" "$host" "${CLOSURES[$n]}" ""
        fi
    done
    configure_session
    for n in "${!HOSTS[@]}"; do
        host=${HOSTS[$n]}
        if [[ "$action" != boot || "${HOST_PLATFORM[$host]}" != darwin ]]; then
            activate_system "$host" "${CLOSURES[$n]}" "$action"
        fi
    done
}
