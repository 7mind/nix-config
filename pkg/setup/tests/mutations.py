"""Negative controls for test_setup.py: each single change to the setup program must fail the suite.

    SETUP=$(nix build .#setup --no-link --print-out-paths)/bin/setup python3 pkg/setup/tests/mutations.py

Each change is made to a copy of the program SETUP names, which holds the text
of setup.sh and of the two functions for nix eval as they stand. The flake
check does not run this: it takes a minute or two. One control needs ssh-agent
on PATH (its test is skipped without it, and the control then survives).

Not listed, because nothing observable changes:
- signing under -ncs: with -ncs no key is ever loaded, so making copy_closure
  sign regardless does nothing;
- -a on the second grep of check_staged_secrets: GNU grep counts (-c) matching
  lines of binary input without it; it is there for greps that might not.
"""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
import tempfile

if "SETUP" not in os.environ:
    raise SystemExit("SETUP must name the setup program to change; see the head of this file")
TESTS = Path(__file__).resolve().parent
SOURCE = Path(os.environ["SETUP"]).read_text()

MUTATIONS = {
    "rekey without a terminal no longer answers n": (
        " < <(while sleep 1; do echo n; done)", " < /dev/null"),
    "remote command words are not quoted": (
        """        out+="${out:+ }'${word//$single/$escaped}'\"""", """        out+="${out:+ }${word}\""""),
    "autosave does not look for private keys": (
        "        check_staged_secrets\n        run git commit", "        run git commit"),
    "a foreign host is activated here": (
        """        if [[ "$DO_SWITCH" == "true" && "$host" != "$THISHOST" ]] && ! target_index "$host" >/dev/null; then""",
        """        if false; then"""),
    "-n still syncs": (
        """do_git_sync() {\n    if [[ "$DO_GIT" != "true" ]]; then\n        return 0\n    fi""", "do_git_sync() {"),
    "another pinned tool is not started": (
        """    PATH="$CALLER_PATH" exec nix run ".#setup" "${NIX_ARGS[@]}" -- "${ORIGINAL_ARGS[@]}" --flake-dir "$FLAKE_DIR"\n""", "    true\n"),
    "the signing key is not compared with the declared public key": (
        """        [[ "$derived" == "$public" ]] || die""", """        [[ -n "$derived" ]] || die"""),
    "a key inside the checkout is accepted": (
        '[[ "$file" != "$FLAKE_DIR" && "$file" != "$FLAKE_DIR"/* && "$canonical" != "$FLAKE_DIR" && "$canonical" != "$FLAKE_DIR"/* ]]',
        "true"),
    "the explicit signing key is not checked before staging": (
        '    if [[ -n "$SYSTEM_SIGNING_KEY" ]]; then check_key_location "$SYSTEM_SIGNING_KEY"; fi\n', ""),
    "other accounts are activated without sudo": (
        """        as_owner=(sudo -H -u "$owner")""", """        as_owner=()"""),
    "no backup extension": ("export HOME_MANAGER_BACKUP_EXT=hmbak\n", ""),
    "activation keeps the caller's directory": ("fi\ncd /\nprogram", "fi\nprogram"),
    "nix is not put on the owner's PATH": (
        """export PATH="$HOME/.nix-profile/bin:/nix/var/nix/profiles/default/bin:$PATH"\n""", ""),
    "commit before the switch": (
        "    release_attic\n    do_switch\n    commit_and_push\n", "    release_attic\n    commit_and_push\n    do_switch\n"),
    "system profile applied although ready": (
        """    if [[ "$state" == "ready" ]]; then""", """    if [[ "$state" == "never" ]]; then"""),
    "system profile applied without sudo": (
        """        run sudo -H "$SYSTEM_INSTALLER" --apply""", """        run "$SYSTEM_INSTALLER" --apply"""),
    "system profile built without a profile that names one": (
        """    if [[ -z "$installer" ]]; then\n        return 0\n    fi\n    echo "    Building the system profile""",
        """    echo "    Building the system profile"""),
    "another host's profile brings this host's system profile": (
        """        if [[ "${PROFILE_HOSTS[$i]}" != "$THISHOST" || -z "${PROFILE_INSTALLERS[$i]}" ]]; then""",
        """        if [[ -z "${PROFILE_INSTALLERS[$i]}" ]]; then"""),
    "profiles that name different installers are accepted": (
        """            die "the profiles of ${THISHOST} name different system profile installers""",
        """            echo "the profiles of ${THISHOST} name different system profile installers"""),
    "closures are copied unsigned": (
        '        run nix store sign --key-file "$key" --recursive "$closure"\n', "        true\n"),
    "offline still pushes": (
        """    elif [[ "$DO_OFFLINE" == "true" ]]; then\n        echo "    ${LABEL}: not pushing (--offline)"\n""", ""),
    "-np still pushes": (
        """    if [[ "$DO_PUSH" != "true" ]]; then\n        echo "    ${LABEL}: not pushing (-np)"\n    elif""", "    if"),
    "--user is ignored": (
        """            if [[ ${#USERS[@]} -gt 0 ]] && ! contains "${PROFILE_USERS[$i]}" "${USERS[@]}"; then""",
        """            if false; then"""),
    "PEM private keys are not recognised": ("|-----BEGIN ([A-Z0-9]+ )*PRIVATE KEY-----", ""),
    "age identities are not recognised": ("AGE-SECRET-KEY-1[A-Z0-9]{58}|", ""),
    "the address names the host": (
        """    host=$(sed -n 1p <<< "$report")""", """    host=${addr#*@}"""),
    "an address override does not check the expected host": (
        '''    [[ -z "$expected" || "$host" == "$expected" ]] || die "expected host '$expected', but $addr reports '$host'"\n''', ""),
    "a branch without upstream is pushed": (
        """    elif [[ -z "$upstream" ]]; then\n        echo "    ${LABEL}: no upstream configured for the current branch, skipping push"\n""", ""),
    "a failed activation is ignored": (
        """        PATH="$CALLER_PATH" "${as_owner[@]}" sh -c "$ACTIVATE" "${arguments[@]}"\n    fi""",
        """        PATH="$CALLER_PATH" "${as_owner[@]}" sh -c "$ACTIVATE" "${arguments[@]}" || true\n    fi"""),
    "closures are copied after the first activation": (
        """    for n in "${!SELECTED[@]}"; do\n        activate_profile "$n"\n    done""",
        """    for n in "${!SELECTED[@]}"; do\n        activate_profile "$n"\n        if t=$(target_index "${PROFILE_HOSTS[${SELECTED[$n]}]}"); then copy_closure "$n" "${TARGET_ADDRS[$t]}"; fi\n    done"""),
    "switch-package does not change the build output": (
        "                PROFILE_OUTPUT=switchPackage\n", ""),
    "switch-package invokes bare activate": (
        "                PROFILE_COMMAND=(bin/switch-home /etc/smind/home-manager /etc/NIXOS)\n", ""),
    "explicit remote builders do not disable local jobs": (
        '        BUILD_ARGS+=(--max-jobs 0)\n', '        true\n'),
    "switch is on by default": ("DO_SWITCH=false\n", "DO_SWITCH=true\n"),
    "sync does not rebase": (
        """    if ! run git -C "$repo" rebase '@{u}'; then""", """    if ! true; then"""),
    "sync leaves the stash behind": (
        """        run git -C "$repo" stash pop || {""", """        true || {"""),
    "offline is not passed to nix": ("                NIX_ARGS=(--offline)\n", ""),
    "rekey runs after the builds": (
        "    do_rekey\n    inhibit_attic\n    do_build\n", "    inhibit_attic\n    do_build\n    do_rekey\n"),
    # From the review of 2026-12-07: its findings, and changes it found the tests blind to.
    "the key check does not look into files marked binary": (
        """    count=$(git diff --cached --text --no-color""", """    count=$(git diff --cached --no-color"""),
    "a branch whose upstream has another name is pushed": (
        """    elif [[ "$(git config "branch.${branch}.merge")" != "refs/heads/${branch}" ]]; then""",
        """    elif false; then"""),
    "git add . is not printed": ("    run git add .\n", "    git add .\n"),
    "git add -A is not printed": ("    run git add -A\n", "    git add -A\n"),
    "offline is not passed to the flake update": (
        """        run nix flake update "${NIX_ARGS[@]}\"""", """        run nix flake update"""),
    "offline is not passed to the signing key lookup": (
        """ --apply "$SIGNING_KEY_LINE" "${NIX_ARGS[@]}")""", """ --apply "$SIGNING_KEY_LINE")"""),
    "offline is not passed to the system profile build": (
        """        --out-link "${ROOTS}/system-${THISHOST}" "${BUILD_ARGS[@]}" "${NIX_ARGS[@]}\"""",
        """        --out-link "${ROOTS}/system-${THISHOST}" "${BUILD_ARGS[@]}\""""),
    "offline is not passed to the rekey app without a terminal": (
        '        run nix run "$app" "${NIX_ARGS[@]}" <', '        run nix run "$app" <'),
    "a stash that saved nothing still counts as pushed": (
        """        if [[ "$(git -C "$repo" rev-parse --quiet --verify refs/stash || true)" != "$stash_before" ]]; then""",
        """        if true; then"""),
    "unresolved conflicts are staged": ("    check_no_conflicts\n", ""),
    "a failed build is ignored": (
        '    run nix build "$attr" --out-link "$out" "${BUILD_ARGS[@]}" "${NIX_ARGS[@]}"\n',
        '    run nix build "$attr" --out-link "$out" "${BUILD_ARGS[@]}" "${NIX_ARGS[@]}" || true\n'),
    "a failed remote activation is ignored": (
        """        "${session[@]}" "$(quote "${as_owner[@]}" sh -c "$ACTIVATE" "${arguments[@]}")\"\n""",
        """        "${session[@]}" "$(quote "${as_owner[@]}" sh -c "$ACTIVATE" "${arguments[@]}")" || true\n"""),
    "closures are signed after the copy": (
        """    echo "    Copying ${name} to ${addr}..."\n    run nix copy "${copy_args[@]}" --to "ssh-ng://${addr}?compress=true" "$closure"\n""",
        """    echo "    Copying ${name} to ${addr}..."\n    run nix copy "${copy_args[@]}" --to "ssh-ng://${addr}?compress=true" "$closure"\n    if [[ -n "$key" ]]; then run nix store sign --key-file "$key" --recursive "$closure"; fi\n"""),
    "fine-grained GitHub tokens are not recognised": ("|github_pat_[A-Za-z0-9_]{82}", ""),
    "a restarted tool loses its arguments": (
        """ exec nix run ".#setup" "${NIX_ARGS[@]}" -- "${ORIGINAL_ARGS[@]}" --flake-dir""",
        """ exec nix run ".#setup" "${NIX_ARGS[@]}" -- --flake-dir"""),
    "a failed fetch is ignored": (
        """    run git -C "$repo" fetch "$remote" || {\n        echo "Error: failed to fetch ${label} from ${remote}" >&2\n        return 1""",
        """    run git -C "$repo" fetch "$remote" || {\n        echo "Error: failed to fetch ${label} from ${remote}" >&2\n        return 0"""),
    "a failed push is ignored": ("        run git push\n", "        run git push || true\n"),
    "the system profile is built for a host deployed over ssh": (
        """    if target_index "$THISHOST" >/dev/null; then\n        return 0\n    fi\n    local i installer=""\n""",
        """    local i installer=""\n"""),
    "-v traces the added lines": (
        """    local count\n    count=$(git diff""", """    local count added\n    added=$(git diff --cached --text -U0)\n    count=$(git diff"""),
    # From the reviewer's check of the corrections.
    "added lines are lost after a NUL byte": (
        """ | grep -a -E '^\\+' | """, """ | grep -E '^\\+' | """),
    "a branch whose upstream is gone is pushed again": (
        """    upstream=$(git rev-parse --quiet --verify --abbrev-ref '@{u}' 2>/dev/null || true)""",
        """    upstream=$(git rev-parse --abbrev-ref '@{u}' 2>/dev/null || true)"""),
    "a stash that cannot be re-applied is ignored": (
        """the stash entry was kept (see 'git -C ${repo} stash list'). Resolve manually." >&2\n            return 1""",
        """the stash entry was kept (see 'git -C ${repo} stash list'). Resolve manually." >&2\n            return 0"""),
    "the rebase abort is not printed": (
        """        run git -C "$repo" rebase --abort || true""", """        git -C "$repo" rebase --abort || true"""),
    "the stash pop after a failed rebase is not printed": (
        """            run git -C "$repo" stash pop || true""", """            git -C "$repo" stash pop || true"""),
    "the signing key check is not printed": (
        """        echo "    \\$ nix key convert-secret-to-public < ${file}"\n""", ""),
    "a failed selection is reported under the previous phase": (
        '        PHASE="Selecting the profiles of: ${HOSTS[*]}"\n', '        true\n'),
    "a failed sync is reported under the previous phase": (
        """    PHASE="Syncing ${LABEL} with upstream"\n""", ""),
    "a terminal is not passed on to ssh": (
        '        TARGET_SESSION=(ssh -t)\n', '        TARGET_SESSION=(ssh -T -n -o BatchMode=yes)\n'),
    "boot mode activates a Darwin system": (
        '        if [[ "$action" != boot || "${HOST_PLATFORM[$host]}" != darwin ]]; then\n', '        if true; then\n'),
    "the OS rekey policy can fail without stopping the build": (
        '        run "$REKEY_WITH" "${NIX_ARGS[@]}" -- "${HOSTS[@]}"\n',
        '        run "$REKEY_WITH" "${NIX_ARGS[@]}" -- "${HOSTS[@]}" || true\n'),
    "offline builds still publish to Attic": (
        ' || "$DO_OFFLINE" == true ]]; then return 0; fi\n', ' ]]; then return 0; fi\n'),
    # The package: the checkout is named, not where the program lies, and the
    # tool is pinned by the checkout.
    "--flake-dir is ignored": (
        """                FLAKE_DIR="$2"\n                shift 2""", """                shift 2"""),
    "--flake-dir=DIR is ignored": (
        """                FLAKE_DIR="${1#*=}"\n""", ""),
    "the environment does not name the checkout": (
        """FLAKE_DIR="${NIX_CONFIG_FLAKE_DIR:-$PWD}\"""", """FLAKE_DIR="$PWD\""""),
    "a directory without a flake is taken for a checkout": (
        """    [[ -f "${FLAKE_DIR}/flake.nix" ]] || die""", """    true || die"""),
    "a restarted tool restarts again": (
        """    if [[ -n "${NIX_CONFIG_SETUP_RESTARTED:-}" ]]; then\n        return 0\n    fi\n""", ""),
    "a restarted tool is not told so": ("    export NIX_CONFIG_SETUP_RESTARTED=1\n", ""),
    "the restart forgets the checkout": (
        """ exec nix run ".#setup" "${NIX_ARGS[@]}" -- "${ORIGINAL_ARGS[@]}" --flake-dir "$FLAKE_DIR"\n""",
        """ exec nix run ".#setup" "${NIX_ARGS[@]}" -- "${ORIGINAL_ARGS[@]}"\n"""),
    "the restart is not printed": (
        """    show nix run ".#setup" "${NIX_ARGS[@]}" -- "${ORIGINAL_ARGS[@]}" --flake-dir "$FLAKE_DIR"\n""", ""),
    "the pinned tool is asked for after every sync": (
        """    if [[ "$before" != "$(git rev-parse --quiet --verify HEAD || true)" ]]; then\n        restart_if_replaced""",
        """    if true; then\n        restart_if_replaced"""),
    "the tool that is running is restarted": (
        """    if [[ "$pinned" == "$SELF" ]]; then\n        return 0\n    fi\n""", ""),
    "a flake that does not export the tool stops the run": (
        """going on with the setup that is running"\n        return 0""", """going on with the setup that is running"\n        return 1"""),
    "the error of a flake without the tool is shown": (
        """"${NIX_ARGS[@]}" 2>/dev/null); then""", """"${NIX_ARGS[@]}"); then"""),
    "an activation sees the programs of the package": (
        """        PATH="$CALLER_PATH" "${as_owner[@]}" sh -c "$ACTIVATE" "${arguments[@]}\"""",
        """        "${as_owner[@]}" sh -c "$ACTIVATE" "${arguments[@]}\""""),
    "a restarted tool starts with the programs of the first": (
        """    PATH="$CALLER_PATH" exec nix run""", """    exec nix run"""),
    "the agent socket is not probed inside tmux": (
        """    [[ -n "${SSH_CONNECTION:-}" || -n "${TMUX:-}" ]] || return 0""", """    [[ -n "${SSH_CONNECTION:-}" ]] || return 0"""),
    "the agent socket is not probed in an ssh session": (
        """    [[ -n "${SSH_CONNECTION:-}" || -n "${TMUX:-}" ]] || return 0""", """    [[ -n "${TMUX:-}" ]] || return 0"""),
    "-nrs still probes the agent socket": (
        """    if [[ "$DO_RESOCK" != "true" ]]; then\n        return 0\n    fi\n""", ""),
    # From the review of the package (2026-12-07).
    "who runs setup is asked of the id that comes with the package": (
        """        login="$(PATH="$CALLER_PATH" id -un)\"""", """        login="$(id -un)\""""),
    "the pinned tool is asked for by the path of the checkout": (
        """    if ! pinned=$(nix eval --raw ".#setup\"""", """    if ! pinned=$(nix eval --raw "${FLAKE_DIR}#setup\""""),
    "the pinned tool is started by the path of the checkout": (
        """ exec nix run ".#setup\"""", """ exec nix run "${FLAKE_DIR}#setup\""""),
    "the listing does not ask for the installers": (
        """${(profile.systemProfile or { installer = ""; }).installer}""", """${({ installer = ""; }).installer}"""),
    "no signing key is read": (
        """let key = profile.signingKey or null; in""", """let key = null; in"""),
    "the installer is not the one the metadata names": (
        """    SYSTEM_INSTALLER="${SYSTEM_PROFILE}/${installer}\"""", """    SYSTEM_INSTALLER="${SYSTEM_PROFILE}/bin/system-installer\""""),
    "an installer that refuses is taken for one that reports": (
        """    state=$("$SYSTEM_INSTALLER" --check) || {""", """    state=$("$SYSTEM_INSTALLER" --check || true) || {"""),
    "what a refusing installer printed is dropped": (
        """refuses (exit ${status})${state:+: ${state}}" >&2""", """refuses (exit ${status})" >&2"""),
    "a refusing installer's exit status is replaced": (
        """        exit "$status"\n    }\n    if [[ "$state" == "ready" ]]; then""", """        exit 1\n    }\n    if [[ "$state" == "ready" ]]; then"""),
    "what resock finds is not used": (
        """    if export_line="$(resock)"; then""", """    if false; then"""),
    "the tool does not know itself behind a link": (
        """SELF="$(dirname -- "$(dirname -- "$(realpath -- "${BASH_SOURCE[0]}")")")\"""",
        """SELF="$(dirname -- "$(dirname -- "${BASH_SOURCE[0]}")")\""""),
    "a search path for cd takes the checkout elsewhere": (
        """    FLAKE_DIR="$(CDPATH='' cd -- "$FLAKE_DIR" && pwd -P)\"""", """    FLAKE_DIR="$(cd -- "$FLAKE_DIR" && pwd -P)\""""),
}


def suite(setup_text: str) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory(prefix="setup-mutation-") as directory:
        program = Path(directory) / "bin" / "setup"
        program.parent.mkdir()
        program.write_text(setup_text)
        program.chmod(0o755)
        result = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", str(TESTS)],
                                env={**os.environ, "SETUP": str(program)}, capture_output=True, text=True)
        failed = [line.split()[1] for line in result.stderr.splitlines() if line.startswith(("FAIL:", "ERROR:"))]
        return result.returncode == 0, ", ".join(failed)


def control(item: tuple[str, tuple[str, str]]) -> tuple[str, bool]:
    name, (old, new) = item
    if SOURCE.count(old) != 1:
        return f"NOT APPLIED ({SOURCE.count(old)} matches): {name}", False
    passed, detail = suite(SOURCE.replace(old, new))
    return (f"SURVIVED: {name}" if passed else f"caught  : {name} <- {detail}"), not passed


passed, detail = suite(SOURCE)
print(f"unchanged setup: {'pass' if passed else 'FAIL ' + detail}")
survivors = 0 if passed else 1
# The suites wait on git and bash more than they compute.
with ThreadPoolExecutor(max_workers=os.cpu_count()) as pool:
    for line, caught in pool.map(control, MUTATIONS.items()):
        print(line, flush=True)
        survivors += 0 if caught else 1
print(f"{len(MUTATIONS)} mutations, {survivors} not caught")
sys.exit(1 if survivors else 0)
