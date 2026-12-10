"""The setup program run against stand-ins for nix, ssh, sudo and hostname; git is real.

SETUP names the program under test: the packaged one, as the flake check runs
it, or for work on the text
    SETUP=$(nix build .#setup --no-link --print-out-paths)/bin/setup python3 -m unittest discover -s pkg/setup/tests

The stand-ins append one line per call to a log (tool, then its arguments in
shell quoting), which the tests read. A built "closure" is a directory whose
activate script logs who ran it and how. The ssh stand-in hands the remote
command to a shell, as sshd does, so the quoting is the real one. The checkout
pins its setup tool as a real one's lock file does: the tracked file tool-pin
names the package, and without it the pinned tool is the one under test. The
stand-ins run under the bash of the test run: a Nix build has no /usr/bin/env.

The nix stand-in does not apply the functions it is handed with --apply; what
they make of a flake's metadata is checked by evaluation, in default.nix here.
"""
import os
from pathlib import Path
import pty
import pwd
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import textwrap
import time
import unittest

if "SETUP" not in os.environ:
    raise SystemExit("SETUP must name the setup program under test; see the head of this file")
SETUP = Path(os.environ["SETUP"]).resolve()
# What the program takes for its own package: two levels above the real file.
PACKAGE = SETUP.parents[1]
SOURCES = Path(__file__).resolve().parents[1]
ME = pwd.getpwuid(os.getuid()).pw_name

NIX = r"""#!BASH
{ printf nix; printf ' %q' "$@"; printf '\n'; } >> "$LOG"
echo "${SSH_AUTH_SOCK:-unset}" >> "$FIXTURE/agent-sockets"
# The function of every --apply, as it came: the log above quotes it for a shell.
for ((n = 1; n < $#; n++)); do
  if [[ "${!n}" == --apply ]]; then m=$((n + 1)); printf '%s\0' "${!m}" >> "$FIXTURE/applied"; fi
done
case "$1" in
  eval)
    case "$3" in
      .#homeMeta) cat "$FIXTURE/home-meta" ;;
      .#hostMeta) cat "$FIXTURE/host-meta" ;;
      .#homeMeta.*)
        profile=${3#*homeMeta.\"}
        cat "$FIXTURE/signing/${profile%%\"*}" 2>/dev/null || true ;;
      .#setup)
        [[ ! -e "$FIXTURE/no-tool" ]] || { echo "error: flake does not provide attribute 'setup'" >&2; exit 1; }
        cat tool-pin 2>/dev/null || printf %s "$SETUP_PACKAGE" ;;
      *)
        case "$*" in
          *builtins.currentSystem*) printf x86_64-linux ;;
          *) echo "stand-in nix: unexpected eval: $*" >&2; exit 64 ;;
        esac ;;
    esac ;;
  build)
    [[ ! -e "$FIXTURE/fail-build" ]] || exit 1
    if [[ -n ${BUILD_GATE:-} ]]; then
      touch "$BUILD_GATE.ready"
      until [[ -e "$BUILD_GATE.release" ]]; do sleep 0.02; done
    fi
    closure="$FIXTURE/store/$(printf %s "$2" | tr -c 'A-Za-z0-9@._-' _)"
    mkdir -p "$closure"
    printf '#!%s\n' "$BASH" | tee "$closure/activate" > "$closure/installer"
    cat >> "$closure/activate" <<'ACTIVATE'
closure=$(basename "$(dirname "$0")")
echo "activate $closure as=${STUB_SUDO_USER:-self} via=${STUB_REMOTE:-local} backup=${HOME_MANAGER_BACKUP_EXT:-unset} pwd=$PWD path=${PATH%%:*}" >> "$LOG"
echo "activation-path $PATH" >> "$LOG"
[[ ! -e "$FIXTURE/fail-activate" ]] || exit 17
ACTIVATE
    cat >> "$closure/installer" <<'INSTALLER'
case "$1" in
  --check) cat "$FIXTURE/system-state"; [[ ! -e "$FIXTURE/installer-refuses" ]] || exit 2 ;;
  --apply) echo "system-apply as=${STUB_SUDO_USER:-self}" >> "$LOG" ;;
esac
INSTALLER
    chmod +x "$closure/activate" "$closure/installer"
    if [[ "$2" == *.switchPackage ]]; then
      mkdir -p "$closure/bin"
      printf '#!%s\n' "$BASH" > "$closure/bin/switch-home"
      cat >> "$closure/bin/switch-home" <<'SWITCH'
[[ $# == 2 && "$1" == /etc/smind/home-manager && "$2" == /etc/NIXOS ]] || exit 64
echo "switch-home as=${STUB_SUDO_USER:-self} via=${STUB_REMOTE:-local}" >> "$LOG"
[[ ! -e "$FIXTURE/fail-switch-home" ]] || exit 23
SWITCH
      chmod +x "$closure/bin/switch-home"
      rm "$closure/activate"
    fi
    # Every closure holds every installer the metadata names, where it names it.
    cut -f5 "$FIXTURE/home-meta" | while read -r installer; do
      if [[ -n "$installer" ]]; then
        mkdir -p "$closure/$(dirname "$installer")"
        cp "$closure/installer" "$closure/$installer"
      fi
    done
    if [[ "$2" == .#nixosConfigurations.* || "$2" == .#darwinConfigurations.* ]]; then
      mkdir -p "$closure/bin" "$closure/sw/bin"
      for program in "$closure/bin/switch-to-configuration" "$closure/sw/bin/darwin-rebuild"; do
        printf '#!%s\nprintf "system-activate %%s %%s as=%%s\\n" "$0" "$*" "${STUB_SUDO_USER:-self}" >> "$LOG"\n' "$BASH" > "$program"
        chmod +x "$program"
      done
    fi
    while [[ $# -gt 0 ]]; do
      if [[ "$1" == --out-link ]]; then ln -sfn "$closure" "$2"; fi
      shift
    done ;;
  key) sed s/secret/public/ ;;
  run)
    # The setup tool that the checkout pins, started the way a launcher does.
    if [[ "$2" == .#setup ]]; then
      pinned=$(cat tool-pin)
      while [[ "$1" != -- ]]; do shift; done
      shift
      exec "$pinned/bin/setup" "$@"
    fi
    # What the pinned agenix-rekey app does with a source it cannot decrypt:
    # drop pending input, ask, take end of input for "retry". An "n" gives up
    # on that secret only; the app goes on and exits 0, the ciphertext is
    # missing, and the build then fails on it.
    if [[ -e "$FIXTURE/rekey-cannot-decrypt" ]]; then
      touch "$FIXTURE/fail-build"
      for attempt in 1 2 3; do
        while read -r -t 0.01 pending; do true; done
        read -r response || true
        if [[ "$response" == n ]]; then echo "rekey aborted" >> "$LOG"; exit 0; fi
      done
      echo "rekey retried" >> "$LOG"
    fi ;;
  copy) [[ ! -e "$FIXTURE/fail-copy" ]] || exit 1 ;;
  config)
    [[ "$2" == show && "$3" == builders ]] || exit 64
    cat "$FIXTURE/builders" ;;
  store|flake) ;;
  *) echo "stand-in nix: unexpected call: $*" >&2; exit 64 ;;
esac
"""

SSH = r"""#!BASH
{ printf ssh; printf ' %q' "$@"; printf '\n'; } >> "$LOG"
while [[ "$1" == -* ]]; do
  if [[ "$1" == -o ]]; then shift; fi
  shift
done
address=$1
shift
if [[ "$1" == "hostname -s && id -un" ]]; then
  cat "$FIXTURE/remote/$address"
elif [[ "$1" == 'if [ ! -e /run/current-system ];'* ]]; then
  [[ -f "$FIXTURE/query/$address" ]] || exit 1
  cat "$FIXTURE/query/$address"
else
  STUB_REMOTE=$address exec sh -c "$1"
fi
"""

SUDO = r"""#!BASH
{ printf sudo; printf ' %q' "$@"; printf '\n'; } >> "$LOG"
user=root
while [[ "$1" == -* ]]; do
  if [[ "$1" == -u ]]; then user=$2; shift; fi
  shift
done
if [[ "$1" == env && "$2" == nix-env ]] || [[ "$1" == nix-env ]]; then exit 0; fi
if [[ "$1" == /fixture/system/nix ]]; then exit 0; fi
STUB_SUDO_USER=$user exec "$@"
"""

HOSTNAME = r"""#!BASH
cat "$FIXTURE/hostname"
"""

# The machine's id: it knows a login that the id of the package would not.
UNAME = r"""#!BASH
if [[ "$1" == -s && -e "$FIXTURE/os" ]]; then cat "$FIXTURE/os"; else exec "$REAL_UNAME" "$@"; fi
"""

ID = r"""#!BASH
if [[ "$*" == -un && -e "$FIXTURE/login" ]]; then
  cat "$FIXTURE/login"
else
  exec "$REAL_ID" "$@"
fi
"""

# Assembled here: written out, these lines would be refused by the autosave of
# the checkout this file lives in.
AGE_KEY = "AGE-SECRET-KEY-1" + "Q" * 58
PEM_KEY = "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nb3BlbnNzaA==\n-----END OPENSSH " + "PRIVATE KEY-----\n"
GITHUB_TOKENS = ("ghp_" + "a" * 36, "github_pat_" + "b" * 82)


class SetupCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="setup-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.fixture = self.tmp / "fixture"
        self.log = self.tmp / "log"
        self.state = self.tmp / "state"
        (self.fixture / "remote").mkdir(parents=True)
        (self.fixture / "signing").mkdir()
        (self.tmp / "home").mkdir()
        self.log.write_text("")
        stand_ins = self.tmp / "bin"
        stand_ins.mkdir()
        for name, text in (("nix", NIX), ("ssh", SSH), ("sudo", SUDO), ("hostname", HOSTNAME), ("id", ID), ("uname", UNAME)):
            (stand_ins / name).write_text(text.replace("#!BASH", "#!" + shutil.which("bash"), 1))
            (stand_ins / name).chmod(0o755)
        (self.fixture / "hostname").write_text("here\n")
        (self.fixture / "system-state").write_text("ready\n")
        # Two accounts here, two on a host reached as deploy@far-address, one elsewhere.
        self.declare_profiles()
        (self.fixture / "remote" / "deploy@far-address").write_text("far\ndeploy\n")
        self.environment = {
            "PATH": f"{stand_ins}:{os.environ['PATH']}",
            "HOME": str(self.tmp / "home"),
            "XDG_STATE_HOME": str(self.state),
            "LOG": str(self.log),
            "FIXTURE": str(self.fixture),
            "SETUP_PACKAGE": str(PACKAGE),
            "REAL_ID": shutil.which("id"),
            "REAL_UNAME": shutil.which("uname"),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }
        self.origin = self.tmp / "origin.git"
        # Its name is how the program refers to the checkout in its messages.
        self.checkout = self.tmp / "config"
        self.git(self.tmp, "init", "--quiet", "--bare", "--initial-branch=main", str(self.origin))
        self.git(self.tmp, "init", "--quiet", "--initial-branch=main", str(self.checkout))
        (self.checkout / "flake.nix").write_text("{ }\n")
        self.git(self.checkout, "add", ".")
        self.git(self.checkout, "commit", "--quiet", "-m", "initial")
        self.git(self.checkout, "remote", "add", "origin", str(self.origin))
        self.git(self.checkout, "push", "--quiet", "--set-upstream", "origin", "main")

    def declare_profiles(self, installers=None):
        """What the flake's homeMeta says; installers maps a profile to its system profile's installer."""
        installers = installers or {}
        (self.fixture / "home-meta").write_text("".join(
            f"{name}\t{user}\t{host}\tlinux\t{installers.get(name, '')}\n" for name, user, host in (
                (f"{ME}@here-x86_64", ME, "here"),
                ("other@here-x86_64", "other", "here"),
                ("deploy@far-x86_64", "deploy", "far"),
                ("other@far-x86_64", "other", "far"),
                ("alice@elsewhere-x86_64", "alice", "elsewhere"),
            )))

    def git(self, directory, *arguments):
        return subprocess.run(["git", "-C", str(directory), *arguments], env=self.environment,
                              check=True, capture_output=True, text=True).stdout.strip()

    def setup(self, *arguments, status=0, stdin=subprocess.DEVNULL, directory=None, program=SETUP):
        result = subprocess.run([str(program), *arguments], cwd=directory or self.checkout, env=self.environment,
                                stdin=stdin, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def setup_on_a_terminal(self, *arguments, status=0):
        try:
            primary, secondary = pty.openpty()
        except OSError as error:
            self.skipTest(f"no pseudo-terminal here: {error}")
        try:
            return self.setup(*arguments, status=status, stdin=secondary)
        finally:
            os.close(primary)
            os.close(secondary)

    def calls(self, prefix=""):
        return [line for line in self.log.read_text().splitlines() if line.startswith(prefix)]

    def activation_path(self):
        home = self.environment["HOME"]
        return f"activation-path {home}/.nix-profile/bin:/nix/var/nix/profiles/default/bin:{self.environment['PATH']}"

    def closure(self, profile):
        return self.fixture / "store" / f"._homeConfigurations._{profile}_.activationPackage"

    def upstream_commit(self, path, content):
        other = self.tmp / "colleague"
        if not other.exists():
            self.git(self.tmp, "clone", "--quiet", str(self.origin), str(other))
        (other / path).write_text(content)
        self.git(other, "add", ".")
        self.git(other, "commit", "--quiet", "-m", f"upstream {path}")
        self.git(other, "push", "--quiet")


class Arguments(SetupCase):
    def test_help_needs_no_nix_and_changes_nothing(self):
        output = self.setup("--help")
        self.assertIn("Usage: setup [OPTIONS] [HOST...]", output)
        self.assertIn("builds the current\nhost (here)", output)
        self.assertEqual(self.calls(), [])

    def test_unknown_option_and_missing_values_are_refused_before_any_work(self):
        self.assertIn("Unknown option: --dry-run", self.setup("--dry-run", status=1))
        self.assertIn("--target-host expects", self.setup("--target-host", status=1))
        self.assertIn("--user expects", self.setup("-s", "--user", status=1))
        self.assertIn("--message requires", self.setup("-m", status=1))
        self.assertIn("--flake-dir expects", self.setup("-n", "--flake-dir", status=1))
        self.assertEqual(self.calls(), [])

    def test_the_checkout_is_the_current_directory_the_environment_or_the_option_in_rising_order(self):
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (self.checkout / "new-host.nix").write_text("{ }\n")
        output = self.setup("-n", "-u", ME, directory=elsewhere, status=1)
        self.assertIn(f"no flake.nix in {elsewhere}", output)
        self.assertEqual(self.calls(), [])
        self.environment["NIX_CONFIG_FLAKE_DIR"] = str(self.checkout)
        self.setup("-n", "-u", ME, directory=elsewhere)
        self.assertEqual(len(self.calls("nix build")), 1)
        # It worked in the checkout: nix was shown the new file.
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "A  new-host.nix")
        self.environment["NIX_CONFIG_FLAKE_DIR"] = str(elsewhere)
        self.log.write_text("")
        self.setup("-n", "-u", ME, "--flake-dir", "../config", directory=elsewhere)
        self.assertEqual(len(self.calls("nix build")), 1)
        # In the checkout and with nothing in the environment, the option alone leads elsewhere.
        del self.environment["NIX_CONFIG_FLAKE_DIR"]
        self.assertIn(f"no flake.nix in {elsewhere}", self.setup("-n", "--flake-dir=" + str(elsewhere), status=1))

    def test_a_search_path_for_cd_does_not_lead_to_another_directory(self):
        (self.tmp / "decoys" / "config").mkdir(parents=True)
        self.environment["CDPATH"] = str(self.tmp / "decoys")
        self.setup("--flake-dir", "config", "-n", "-u", ME, directory=self.tmp)
        self.assertEqual(len(self.calls("nix build")), 1)

    def test_list_shows_every_profile_with_its_host_and_account(self):
        output = self.setup("--list")
        self.assertRegex(output, rf"here +{ME} +{ME}@here-x86_64")
        self.assertRegex(output, r"elsewhere +alice +alice@elsewhere-x86_64")
        self.assertEqual(self.calls("nix build"), [])

    def test_the_metadata_is_read_with_the_functions_that_the_package_holds(self):
        (self.fixture / "signing" / "deploy@far-x86_64").write_text(f"{self.tmp}/missing\tpublic")
        self.setup("-n", "-s", "-t", "deploy@far-address", "-u", "deploy", status=1)
        listing, key = [shlex.split(call)[:5] for call in self.calls("nix eval")]
        self.assertEqual(listing, ["nix", "eval", "--raw", ".#homeMeta", "--apply"])
        self.assertEqual(key, ["nix", "eval", "--raw", '.#homeMeta."deploy@far-x86_64"', "--apply"])
        self.assertEqual((self.fixture / "applied").read_text().split("\0"), [
            (SOURCES / "meta-lines.nix").read_text(), (SOURCES / "signing-key-line.nix").read_text(), ""])


class LocalDeployment(SetupCase):
    def test_default_builds_every_profile_of_this_host_and_activates_nothing(self):
        head = self.git(self.checkout, "rev-parse", "HEAD")
        output = self.setup("-n")
        builds = self.calls("nix build")
        self.assertEqual(len(builds), 2)
        self.assertIn(f'homeConfigurations.\\"{ME}@here-x86_64\\".activationPackage', builds[0])
        self.assertIn('homeConfigurations.\\"other@here-x86_64\\".activationPackage', builds[1])
        root = self.state / "nix-config/builds" / f"{ME}@here-x86_64"
        self.assertEqual(Path(os.readlink(root)), self.closure(f"{ME}@here-x86_64"))
        self.assertEqual(self.calls("activate") + self.calls("sudo") + self.calls("ssh"), [])
        self.assertIn("nothing was activated", output)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), head)
        # A printed command can be typed as it stands.
        self.assertIn(f"""    $ nix build '.#homeConfigurations."{ME}@here-x86_64".activationPackage' --out-link {root}\n""", output)

    def test_switch_activates_each_profile_as_its_account_after_all_builds(self):
        output = self.setup("-n", "-s")
        log = self.calls()
        activations = self.calls("activate")
        self.assertEqual(activations, [
            f"activate {self.closure(f'{ME}@here-x86_64').name} as=self via=local backup=hmbak pwd=/ path={self.tmp}/home/.nix-profile/bin",
            f"activate {self.closure('other@here-x86_64').name} as=other via=local backup=hmbak pwd=/ path={self.tmp}/home/.nix-profile/bin",
        ])
        self.assertLess(log.index(self.calls("nix build")[-1]), log.index(activations[0]))
        sudo = self.calls("sudo")
        self.assertEqual(len(sudo), 1)
        self.assertTrue(sudo[0].startswith("sudo -H -u other sh -c "), sudo[0])
        self.assertIn(f'$ sudo -H -u other sh -c "$ACTIVATE" activate {self.closure("other@here-x86_64")}', output)
        self.assertIn("==> Done!", output)
        # An activation gets the PATH setup was started with behind its account's
        # profile, without the programs the package brings for itself.
        self.assertEqual(self.calls("activation-path"), 2 * [self.activation_path()])

    def test_switch_package_builds_without_activation_until_switch_is_requested(self):
        self.setup("-n", "--switch-package", "-u", ME)
        builds = self.calls("nix build")
        self.assertEqual(len(builds), 1)
        self.assertIn(".switchPackage", builds[0])
        self.assertEqual(self.calls("switch-home") + self.calls("activate"), [])

        self.log.write_text("")
        self.setup("-n", "-s", "--switch-package", "-u", ME)
        self.assertIn(".switchPackage", self.calls("nix build")[0])
        self.assertEqual(self.calls("switch-home"), ["switch-home as=self via=local"])
        self.assertEqual(self.calls("activate"), [])

    def test_build_on_restricts_profile_and_system_builds_to_the_selected_builder(self):
        chosen = "ssh-ng://root@worker.example:2222 x86_64-linux /keys/builder 2 1"
        builders_file = self.fixture / "machines"
        builders_file.write_text(f"# fixture\n  {chosen}\nssh://other.example aarch64-linux\n")
        (self.fixture / "builders").write_text(f"@{builders_file}\n")
        self.declare_profiles({f"{ME}@here-x86_64": "bin/system-installer"})
        self.setup("-n", "--offline", "-u", ME, "--build-on", "worker")
        builds = [shlex.split(call) for call in self.calls("nix build")]
        self.assertEqual(len(builds), 2)
        for build in builds:
            self.assertEqual(build[build.index("--builders") + 1], chosen)
            self.assertEqual(build[build.index("--max-jobs") + 1], "0")
            self.assertIn("--offline", build)

    def test_build_on_keeps_local_jobs_only_if_requested(self):
        chosen = "ssh-ng://root@worker.example x86_64-linux"
        (self.fixture / "builders").write_text(f"{chosen}; ssh://other.example aarch64-linux\n")
        self.setup("-n", "-u", ME, "--build-on=worker.example", "--build-on", "here")
        build = shlex.split(self.calls("nix build")[0])
        self.assertEqual(build[build.index("--builders") + 1], chosen)
        self.assertNotIn("--max-jobs", build)

    def test_build_on_rejects_an_ambiguous_or_unknown_builder_before_building(self):
        (self.fixture / "builders").write_text("ssh://worker.one x86_64-linux; ssh://worker.two x86_64-linux\n")
        self.assertIn("is ambiguous", self.setup("-n", "--build-on", "worker", status=1))
        self.assertIn("is not a configured builder", self.setup("-n", "--build-on", "unknown", status=1))
        self.assertEqual(self.calls("nix build"), [])

    def test_who_runs_setup_is_what_the_machine_says_not_what_the_package_can_look_up(self):
        # An account that only the host's directory service knows: the id that
        # comes with the package cannot name it.
        (self.fixture / "login").write_text("other\n")
        self.setup("-n", "-s")
        self.assertEqual([call.split()[2] for call in self.calls("activate")], ["as=" + ME, "as=self"])
        self.assertEqual(len(self.calls(f"sudo -H -u {ME} sh -c")), 1)
        self.assertEqual(self.calls("sudo -H -u other"), [])

    def test_user_selects_one_account_and_an_unknown_one_stops_before_builds(self):
        self.setup("-n", "-s", "--user", "other")
        self.assertEqual(len(self.calls("nix build")), 1)
        self.assertEqual(len(self.calls("activate")), 1)
        self.assertIn("as=other", self.calls("activate")[0])
        self.log.write_text("")
        self.assertIn("has no profile for: nobody", self.setup("-n", "-s", "-u", "nobody", status=1))
        self.assertEqual(self.calls("nix build"), [])

    def test_unknown_host_is_refused(self):
        output = self.setup("-n", "nowhere", status=1)
        self.assertIn("Unknown host 'nowhere'", output)
        self.assertIn("Failed (exit 1) during: Selecting the profiles of: nowhere", output)
        self.assertEqual(self.calls("nix build"), [])

    def test_a_linked_worktree_is_a_checkout_like_any_other(self):
        linked = self.tmp / "linked"
        self.git(self.checkout, "worktree", "add", "--quiet", "-b", "linked", str(linked))
        (linked / "new-host.nix").write_text("{ }\n")
        output = self.setup("-u", ME, directory=linked)
        self.assertIn("linked: no upstream configured for the current branch, skipping push", output)
        self.assertEqual(self.git(linked, "show", "HEAD:new-host.nix"), "{ }")
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")

    def test_another_host_can_be_built_but_is_never_activated_here(self):
        self.setup("-n", "elsewhere")
        self.assertEqual(len(self.calls("nix build")), 1)
        self.log.write_text("")
        output = self.setup("-n", "-s", "elsewhere", status=1)
        self.assertIn("refusing to activate its profiles here", output)
        self.assertEqual(self.calls("nix build") + self.calls("activate"), [])

    def test_failed_build_stops_before_any_activation_even_with_an_earlier_build_around(self):
        self.setup("-n")
        (self.fixture / "fail-build").touch()
        output = self.setup("-n", "-s", status=1)
        self.assertIn("Failed (exit 1) during: Building:", output)
        self.assertEqual(self.calls("activate"), [])

    def test_failed_activation_stops_the_run_with_its_status_and_nothing_is_committed(self):
        (self.fixture / "fail-activate").touch()
        (self.checkout / "change").write_text("x\n")
        head = self.git(self.checkout, "rev-parse", "HEAD")
        output = self.setup("-s", status=17)
        self.assertIn("Failed (exit 17) during: Switching:", output)
        self.assertEqual(len(self.calls("activate")), 1)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), head)

    def test_refresh_and_rekey_run_before_the_builds(self):
        self.setup("-n", "-r", "-k", "-u", ME)
        log = self.calls()
        update = log.index("nix flake update")
        rekey = log.index(f'nix run .#agenix-rekey-homes.\\"{ME}@here-x86_64\\".x86_64-linux.rekey')
        self.assertLess(update, rekey)
        self.assertLess(rekey, log.index(self.calls("nix build")[0]))

    def test_rekey_without_a_terminal_gives_up_on_an_undecryptable_secret_instead_of_retrying(self):
        (self.fixture / "rekey-cannot-decrypt").touch()
        output = self.setup("-n", "-s", "-k", "-u", ME, status=1)
        self.assertEqual(self.calls("rekey"), ["rekey aborted"])
        # The app itself exits 0; the missing ciphertext stops the build.
        self.assertIn("Failed (exit 1) during: Building:", output)
        self.assertEqual(self.calls("activate"), [])

    def test_every_git_add_is_printed(self):
        (self.checkout / "new-host.nix").write_text("{ }\n")
        trace = self.tmp / "git-trace"
        self.environment["GIT_TRACE"] = str(trace)
        for arguments in (("--list",), ("-n", "-u", ME), ("-np", "-u", ME)):
            trace.write_text("")
            output = self.setup(*arguments)
            added = [line.split("trace: built-in: ", 1)[1] for line in trace.read_text().splitlines()
                     if "trace: built-in: git add" in line]
            self.assertGreaterEqual(len(added), 1, arguments)
            self.assertEqual(output.count("    $ git add "), len(added), (arguments, added))
            for command in added:
                self.assertIn(f"    $ {command}\n", output)

    def test_inside_tmux_or_an_ssh_session_the_agent_socket_is_probed_unless_declined(self):
        # No agent answers in a test run or all of them do: neither stops setup.
        self.environment["XDG_RUNTIME_DIR"] = str(self.tmp)
        self.assertNotIn("resock", self.setup("-n", "-u", ME))
        for session in ("TMUX", "SSH_CONNECTION"):
            self.environment[session] = "set"
            self.assertIn('    $ eval "$(resock)"\n', self.setup("-n", "-u", ME))
            self.assertNotIn("resock", self.setup("-n", "-u", ME, "-nrs"))
            del self.environment[session]

    def test_a_stale_agent_socket_is_replaced_by_a_live_one_for_the_rest_of_the_run(self):
        agent = shutil.which("ssh-agent")
        if agent is None:
            self.skipTest("no ssh-agent here")
        # Where resock looks, and newer than any socket the machine has there.
        live = self.tmp / "home" / ".ssh" / "agent" / "live"
        live.parent.mkdir(parents=True)
        started = subprocess.run([agent, "-a", str(live)], env=self.environment, check=True,
                                 capture_output=True, text=True).stdout
        self.addCleanup(os.kill, int(re.search(r"SSH_AGENT_PID=(\d+)", started).group(1)), signal.SIGTERM)
        stale = self.tmp / "stale"
        self.environment.update(TMUX="set", SSH_AUTH_SOCK=str(stale), XDG_RUNTIME_DIR=str(self.tmp))
        seen = self.fixture / "agent-sockets"
        self.setup("-n", "-u", ME)
        self.assertEqual(set(seen.read_text().split()), {str(live)})
        seen.unlink()
        self.setup("-n", "-u", ME, "-nrs")
        self.assertEqual(set(seen.read_text().split()), {str(stale)})


class SystemProfile(SetupCase):
    def setUp(self):
        super().setUp()
        self.declare_profiles({f"{ME}@here-x86_64": "bin/system-installer"})

    def test_built_with_the_profile_that_names_it_and_applied_as_root_before_activation_when_needed(self):
        (self.fixture / "system-state").write_text("needs-apply\n")
        output = self.setup("-n", "-s")
        log = self.calls()
        self.assertIn('nix build .#systemConfigs.\\"here\\"', "\n".join(log))
        self.assertEqual(self.calls("system-apply"), ["system-apply as=root"])
        self.assertLess(log.index("system-apply as=root"), log.index(self.calls("activate")[0]))
        installer = self.fixture / "store" / "._systemConfigs._here_" / "bin/system-installer"
        self.assertIn(f"    $ {installer} --check\n", output)
        self.assertIn(f"    $ sudo -H {installer} --apply\n", output)

    def test_the_installer_is_the_program_the_metadata_names(self):
        self.declare_profiles({f"{ME}@here-x86_64": "libexec/provision"})
        (self.fixture / "system-state").write_text("needs-apply\n")
        self.setup("-n", "-s", "-u", ME)
        installer = self.fixture / "store" / "._systemConfigs._here_" / "libexec/provision"
        self.assertEqual(self.calls("sudo"), [f"sudo -H {installer} --apply"])
        self.assertEqual(self.calls("system-apply"), ["system-apply as=root"])

    def test_an_installer_that_refuses_stops_the_run_before_any_activation_and_its_reason_is_shown(self):
        (self.fixture / "installer-refuses").touch()
        (self.fixture / "system-state").write_text("not the host this profile was made for\n")
        output = self.setup("-n", "-s", status=2)
        self.assertIn("the installer of the system profile refuses (exit 2): not the host this profile was made for", output)
        self.assertIn("Failed (exit 2) during: Switching:", output)
        self.assertEqual(self.calls("system-apply") + self.calls("activate"), [])

    def test_profiles_of_one_host_that_name_different_installers_are_refused(self):
        self.declare_profiles({f"{ME}@here-x86_64": "bin/system-installer", "other@here-x86_64": "bin/another"})
        output = self.setup("-n", "-s", status=1)
        self.assertIn("name different system profile installers: bin/system-installer, bin/another", output)
        self.assertEqual(self.calls("activate") + self.calls("system-apply"), [])
        self.declare_profiles({f"{ME}@here-x86_64": "bin/system-installer", "other@here-x86_64": "bin/system-installer"})
        self.setup("-n", "-s")
        self.assertEqual(len([call for call in self.calls("nix build") if "systemConfigs" in call]), 1)

    def test_left_alone_when_in_place_and_never_applied_without_switch(self):
        self.setup("-n", "-s")
        self.assertEqual(self.calls("system-apply"), [])
        (self.fixture / "system-state").write_text("needs-apply\n")
        self.setup("-n")
        self.assertEqual(self.calls("system-apply"), [])

    def test_not_built_when_the_profile_that_names_it_is_not_selected(self):
        self.setup("-n", "-s", "-u", "other")
        self.assertNotIn("systemConfigs", self.log.read_text())

    def test_not_built_for_a_profile_of_another_host(self):
        self.declare_profiles({"alice@elsewhere-x86_64": "bin/system-installer"})
        self.setup("-n", "elsewhere")
        self.assertEqual(len(self.calls("nix build")), 1)
        self.assertNotIn("systemConfigs", self.log.read_text())

    def test_not_built_when_this_host_is_deployed_over_ssh(self):
        (self.fixture / "remote" / "loopback").write_text(f"here\n{ME}\n")
        self.setup("-n", "-s", "-ncs", "-t", "loopback")
        self.assertEqual(len(self.calls("activate")), 2)
        self.assertNotIn("systemConfigs", self.log.read_text())


class RemoteDeployment(SetupCase):
    def setUp(self):
        super().setUp()
        self.key = self.tmp / "home" / "far.secret"
        self.key.write_text("secret-far")
        (self.fixture / "signing" / "deploy@far-x86_64").write_text(f"{self.key}\tpublic-far")

    def test_the_target_names_its_host_and_gets_signed_closures_before_any_activation(self):
        output = self.setup("-n", "-s", "--target-host", "deploy@far-address")
        log = self.calls()
        self.assertEqual(log[0], "ssh deploy@far-address hostname\\ -s\\ \\&\\&\\ id\\ -un")
        self.assertIn("deploy@far-address is far, logged in as deploy", output)
        deploy, other = self.closure("deploy@far-x86_64"), self.closure("other@far-x86_64")
        # Only far's profiles; the key is checked before the builds.
        self.assertEqual(len(self.calls("nix build")), 2)
        self.assertLess(log.index("nix key convert-secret-to-public"), log.index(self.calls("nix build")[0]))
        self.assertIn(f"    $ nix key convert-secret-to-public < {self.key}\n", output)
        self.assertEqual(self.calls("nix store"), [f"nix store sign --key-file {self.key} --recursive {deploy}"])
        self.assertLess(log.index(self.calls("nix store")[0]), log.index(self.calls("nix copy")[0]))
        self.assertEqual(self.calls("nix copy"), [
            f"nix copy --to ssh-ng://deploy@far-address\\?compress=true {deploy}",
            f"nix copy --to ssh-ng://deploy@far-address\\?compress=true {other}",
        ])
        self.assertIn("the flake names no signing key for other@far-x86_64", output)
        activations = self.calls("activate")
        self.assertEqual(activations, [
            f"activate {deploy.name} as=self via=deploy@far-address backup=hmbak pwd=/ path={self.tmp}/home/.nix-profile/bin",
            f"activate {other.name} as=other via=deploy@far-address backup=hmbak pwd=/ path={self.tmp}/home/.nix-profile/bin",
        ])
        self.assertLess(log.index(self.calls("nix copy")[-1]), log.index(activations[0]))
        sessions = [call for call in self.calls("ssh") if "activate" in call]
        self.assertTrue(all(call.startswith("ssh -T -n -o BatchMode=yes deploy@far-address ") for call in sessions), sessions)
        self.assertEqual(len(self.calls("sudo -H -u other sh -c")), 1)

    def test_host_override_routes_the_named_host_only_when_switching(self):
        self.setup("-n", "far", "--host-override=far=deploy@far-address", "-u", "deploy")
        self.assertEqual(self.calls("ssh"), [])
        self.log.write_text("")
        self.setup("-n", "-s", "far", "--host-override", "far=deploy@far-address", "-u", "deploy")
        self.assertEqual(len(self.calls("nix copy")), 1)
        self.assertEqual(len(self.calls("activate")), 1)
        self.assertIn("via=deploy@far-address", self.calls("activate")[0])

    def test_host_override_for_the_local_host_leaves_activation_local(self):
        self.setup("-n", "-s", "--host-override=here=deploy@far-address", "-u", ME)
        self.assertEqual(self.calls("ssh") + self.calls("nix copy"), [])
        self.assertIn("via=local", self.calls("activate")[0])

    def test_host_override_mismatching_ssh_identity_refuses_to_build_or_deploy(self):
        (self.fixture / "remote" / "wrong-address").write_text("elsewhere\nalice\n")
        output = self.setup("-n", "-s", "far", "elsewhere", "--host-override", "far=wrong-address", status=1)
        self.assertIn("expected host 'far', but wrong-address reports 'elsewhere'", output)
        self.assertEqual(self.calls("nix build") + self.calls("nix copy") + self.calls("activate"), [])

    def test_remote_switch_package_copies_the_persistent_closure_and_propagates_failure(self):
        (self.fixture / "fail-switch-home").touch()
        (self.checkout / "change").touch()
        head = self.git(self.checkout, "rev-parse", "HEAD")
        self.setup("-np", "-s", "--switch-package", "-t", "deploy@far-address", "-u", "deploy", status=23)
        self.assertEqual(len(self.calls("nix build")), 1)
        self.assertIn(".switchPackage", self.calls("nix build")[0])
        self.assertIn(".switchPackage", self.calls("nix copy")[0])
        self.assertEqual(self.calls("switch-home"), ["switch-home as=self via=deploy@far-address"])
        self.assertEqual(self.calls("activate"), [])
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), head)

    def test_without_switch_the_target_is_only_asked_and_its_profiles_built(self):
        self.setup("-n", "-t", "deploy@far-address")
        self.assertEqual(len(self.calls("ssh")), 1)
        self.assertEqual(len(self.calls("nix build")), 2)
        self.assertEqual(self.calls("nix copy") + self.calls("nix store") + self.calls("nix key") + self.calls("activate"), [])

    def test_a_key_that_does_not_derive_the_declared_public_key_stops_before_builds(self):
        self.key.write_text("secret-of-another-host")
        output = self.setup("-n", "-s", "-t", "deploy@far-address", status=1)
        self.assertIn("does not match the public key declared for deploy@far-x86_64 (public-far)", output)
        self.assertNotIn("secret-of-another-host", output)
        self.assertEqual(self.calls("nix build") + self.calls("nix copy") + self.calls("activate"), [])

    def test_a_missing_key_or_one_inside_the_checkout_stops_before_builds(self):
        self.key.unlink()
        self.assertIn("is not readable on this machine", self.setup("-n", "-s", "-t", "deploy@far-address", status=1))
        inside = self.checkout / "far.secret"
        inside.write_text("secret-far")
        (self.fixture / "signing" / "deploy@far-x86_64").write_text(f"{inside}\tpublic-far")
        self.assertIn("is inside the checkout", self.setup("-n", "-s", "-t", "deploy@far-address", status=1))
        self.assertEqual(self.calls("nix build"), [])

    def test_no_check_sigs_copies_unsigned_and_reads_no_key(self):
        self.setup("-n", "-s", "-ncs", "-t", "deploy@far-address")
        self.assertEqual(self.calls("nix store") + self.calls("nix key"), [])
        self.assertTrue(all(call.startswith("nix copy --no-check-sigs --to ssh-ng://") for call in self.calls("nix copy")))
        self.assertEqual(len(self.calls("activate")), 2)

    def test_a_rejected_copy_stops_before_any_activation(self):
        (self.fixture / "fail-copy").touch()
        output = self.setup("-n", "-s", "-t", "deploy@far-address", status=1)
        self.assertIn("Failed (exit 1) during: Switching:", output)
        self.assertEqual(self.calls("activate"), [])

    def test_a_failed_remote_activation_stops_the_run_with_its_status_and_nothing_is_committed(self):
        (self.fixture / "fail-activate").touch()
        (self.checkout / "change").write_text("x\n")
        head = self.git(self.checkout, "rev-parse", "HEAD")
        output = self.setup("-s", "-t", "deploy@far-address", status=17)
        self.assertIn("Failed (exit 17) during: Switching:", output)
        self.assertEqual(len(self.calls("activate")), 1)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), head)

    def test_on_a_terminal_the_remote_activation_gets_one_too(self):
        self.setup_on_a_terminal("-n", "-s", "-t", "deploy@far-address", "-u", "deploy")
        sessions = [call for call in self.calls("ssh") if "activate" in call]
        self.assertEqual(len(sessions), 1)
        self.assertTrue(sessions[0].startswith("ssh -t deploy@far-address "), sessions[0])

    def test_offline_reaches_every_evaluation_build_app_and_update(self):
        self.declare_profiles({f"{ME}@here-x86_64": "bin/system-installer"})
        self.setup("--offline", "-np", "-s", "-k", "-r", "here", "-t", "deploy@far-address")
        calls = self.calls("nix eval") + self.calls("nix build") + self.calls("nix run") + self.calls("nix flake")
        # Metadata, the current system, two signing keys; four profiles and the
        # system profile; four rekey apps; the update.
        self.assertEqual(len(calls), 4 + 5 + 4 + 1, calls)
        for call in calls:
            self.assertTrue(call.endswith(" --offline"), call)

    def test_local_and_remote_hosts_deploy_in_one_run(self):
        self.setup("-n", "-s", "here", "-t", "deploy@far-address", "-u", ME, "-u", "deploy")
        self.assertEqual([call.split()[2:4] for call in self.calls("activate")],
                         [["as=self", "via=local"], ["as=self", "via=deploy@far-address"]])


class SystemDeployment(SetupCase):
    def setUp(self):
        super().setUp()
        (self.fixture / "os").write_text("Linux\n")
        (self.fixture / "host-meta").write_text(
            "here\tlinux\tfleet\t\nfar\tlinux\tfleet\tfar.example\nmac\tdarwin\tfleet\tmac.example\n")
        (self.fixture / "remote" / "root@far.example").write_text("far\nroot\n")
        (self.fixture / "remote" / "mac.example").write_text("mac\nadmin\n")

    def test_build_only_expands_the_current_platform_in_a_group_and_builds_no_homes(self):
        self.setup("--system", "-n", "+fleet")
        builds = self.calls("nix build")
        self.assertEqual(len(builds), 2)
        self.assertTrue(all(".config.system.build.toplevel" in call for call in builds))
        self.assertEqual(self.calls("ssh") + self.calls("sudo"), [])

    def test_local_nixos_switch_and_boot_set_the_profile_and_run_the_matching_action(self):
        for option, action in [("-s", "switch"), ("-b", "boot")]:
            with self.subTest(action=action):
                self.log.write_text("")
                self.setup("--system", "-n", option)
                sudo = self.calls("sudo")
                self.assertEqual(len(sudo), 2)
                self.assertIn("nix-env -p /nix/var/nix/profiles/system --set", sudo[0])
                self.assertTrue(sudo[1].endswith(f"/bin/switch-to-configuration {action}"), sudo[1])
                self.assertEqual(self.calls("nix copy"), [])

    def test_darwin_builds_system_and_does_not_activate_for_boot(self):
        (self.fixture / "hostname").write_text("mac\n")
        self.setup("--system", "-n", "-b")
        self.assertIn('.#darwinConfigurations.\\"mac\\".system', self.calls("nix build")[0])
        self.assertEqual(self.calls("sudo") + self.calls("ssh") + self.calls("system-activate"), [])
        self.log.write_text("")
        self.setup("--system", "-n", "-s")
        self.assertEqual(len(self.calls("system-activate")), 1)
        self.assertIn("activate as=root", self.calls("system-activate")[0])

    def test_remote_linux_uses_checked_root_route_signs_then_copies_before_activation(self):
        stub = self.tmp / "bin" / "nix-env"
        stub.write_text(f'#!{shutil.which("bash")}\nprintf "profile-set %s\\n" "$*" >> "$LOG"\n')
        stub.chmod(0o755)
        key = self.tmp / "sign-key"
        key.touch()
        self.setup("--system", "-n", "-s", "far", "--sign-with-sudo", "/fixture/system/nix", str(key))
        log = self.calls()
        sign = next(call for call in log if call.startswith("sudo /fixture/system/nix store sign"))
        copy, = self.calls("nix copy")
        self.assertIn("ssh-ng://root@far.example", copy)
        self.assertLess(log.index(sign), log.index(copy))
        self.assertLess(log.index(copy), log.index(self.calls("profile-set")[0]))
        self.assertIn("switch as=self", self.calls("system-activate")[0])

    def test_explicit_root_signing_key_in_the_checkout_is_rejected_before_staging(self):
        inside = self.checkout / "sign-key"
        inside.write_text("inert fixture file\n")
        alias = self.tmp / "alias"
        alias.symlink_to(inside)
        for path in (inside, alias):
            with self.subTest(path=path):
                out = self.setup("--system", "--list", "--sign-with-sudo", "/fixture/system/nix", str(path), status=1)
                self.assertIn("is inside the checkout", out)
                self.assertEqual(self.git(self.checkout, "diff", "--cached", "--name-only"), "")
                self.assertEqual(self.calls(), [])

    def test_remote_darwin_selects_the_copied_profile_and_activates_it_as_root(self):
        self.setup("--system", "-n", "-ncs", "-s", "mac")
        self.assertIn("ssh-ng://mac.example", self.calls("nix copy")[0])
        first, second = self.calls("sudo")
        self.assertIn("sudo -H --preserve-env=PATH env nix-env -p /nix/var/nix/profiles/system --set", first)
        self.assertTrue(second.endswith("/sw/bin/darwin-rebuild activate"), second)
        self.assertIn("activate as=root", self.calls("system-activate")[0])

    def test_linux_target_must_report_the_expected_root_login(self):
        (self.fixture / "remote" / "root@far.example").write_text("far\nother\n")
        self.assertIn("requires root SSH", self.setup("--system", "-n", "-s", "far", status=1))
        self.assertEqual(self.calls("nix build") + self.calls("nix copy") + self.calls("system-activate"), [])

    def test_system_rekey_hook_receives_selected_hosts_and_failure_stops_build(self):
        hook = self.tmp / "rekey-policy"
        hook.write_text(f'#!{shutil.which("bash")}\nprintf "rekey-policy %s %s\\n" "$PWD" "$*" >> "$LOG"\nexit 17\n')
        hook.chmod(0o755)
        self.setup("--system", "-n", "--offline", "-k", "--rekey-with", str(hook), "far", status=17)
        self.assertEqual(self.calls("rekey-policy"), [f"rekey-policy {self.checkout} --offline -- far"])
        self.assertEqual(self.calls("nix build"), [])

    def test_query_reports_a_remote_host_and_an_unreachable_one_without_builds(self):
        (self.fixture / "query").mkdir()
        (self.fixture / "query" / "far.example").write_text("fixture-version\tfixture-time\tfixture-uptime\n")
        output = self.setup("--system", "--query")
        self.assertRegex(output, r"far\s+linux\s+fleet\s+far.example\s+fixture-version\s+fixture-time\s+fixture-uptime")
        self.assertRegex(output, r"mac\s+darwin\s+fleet\s+mac.example\s+unreachable")
        self.assertEqual(self.calls("nix build") + self.calls("sudo"), [])

    def test_invalid_activation_modes_are_rejected_before_nix(self):
        self.assertIn("mutually exclusive", self.setup("--system", "-s", "-b", status=1))
        self.assertIn("--hm-only is incompatible", self.setup("--system", "--hm-only", "-k", status=1))
        self.assertEqual(self.calls(), [])

    def test_family_hm_filters_current_user_and_uses_switch_package_without_system_evaluation(self):
        self.setup("--system", "--hm-only", "-n", "-s", f"+{ME}")
        builds = self.calls("nix build")
        self.assertEqual(len(builds), 1)
        self.assertIn(f'{ME}@here-x86_64', builds[0])
        self.assertIn(".switchPackage", builds[0])
        self.assertEqual(self.calls("switch-home"), ["switch-home as=self via=local"])
        self.assertNotIn("hostMeta", self.log.read_text())

    def test_parallel_builds_share_inhibition_until_the_last_build_finishes(self):
        inhibit = self.tmp / "inhibit"

        def start_build(host):
            gate = self.tmp / host
            process = subprocess.Popen([str(SETUP), "--system", "-n", "--attic", str(inhibit), host],
                                       cwd=self.checkout, env=dict(self.environment, BUILD_GATE=str(gate)),
                                       start_new_session=True, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

            def stop():
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                process.communicate(timeout=10)

            self.addCleanup(stop)
            deadline = time.monotonic() + 10
            while not gate.with_suffix(".ready").exists():
                if process.poll() is not None:
                    self.fail(f"{host} never reached the build:\n{process.communicate()[0]}")
                if time.monotonic() >= deadline:
                    self.fail(f"{host} did not reach the build gate")
                time.sleep(0.02)
            return process, gate.with_suffix(".release")

        first, release_first = start_build("here")
        self.assertTrue(inhibit.is_file())
        second, release_second = start_build("far")
        release_first.touch()
        output, _ = first.communicate(timeout=10)
        self.assertEqual(first.returncode, 0, output)
        self.assertTrue(inhibit.is_file(), "the other build is still running")
        release_second.touch()
        output, _ = second.communicate(timeout=10)
        self.assertEqual(second.returncode, 0, output)
        self.assertFalse(inhibit.exists())

    def test_attic_inhibits_builds_and_bulk_pushes_only_when_enabled(self):
        inhibit = self.tmp / "inhibit"
        attic = self.tmp / "bin" / "attic-push-closure"
        attic.write_text(f'#!{shutil.which("bash")}\n[[ -f "{inhibit}" && $# == 1 ]] || exit 66\nprintf "attic %s\\n" "$1" >> "$LOG"\n')
        attic.chmod(0o755)
        self.setup("--system", "-n", "--attic", str(inhibit))
        self.assertFalse(inhibit.exists())
        self.assertEqual(len(self.calls("attic")), 1)
        self.log.write_text("")
        self.setup("--system", "-n", "--attic", str(inhibit), "--no-cache")
        self.assertFalse(inhibit.exists())
        self.assertEqual(self.calls("attic"), [])
        self.log.write_text("")
        self.setup("--system", "-n", "--attic", str(inhibit), "--offline")
        self.assertFalse(inhibit.exists())
        self.assertEqual(self.calls("attic"), [])
        (self.fixture / "fail-build").touch()
        self.setup("--system", "-n", "--attic", str(inhibit), status=1)
        self.assertFalse(inhibit.exists())
        inhibit.write_text("active other run\n")
        self.log.write_text("")
        self.assertIn("already exists", self.setup("--system", "-n", "--attic", str(inhibit), status=1))
        self.assertEqual(inhibit.read_text(), "active other run\n")
        self.assertEqual(self.calls("nix build"), [])


class Restart(SetupCase):
    """A sync can bring commits that pin another setup tool; the run goes on as that one."""

    def another_tool(self):
        package = self.tmp / "another-tool"
        (package / "bin").mkdir(parents=True)
        text, last = SETUP.read_text(), '\nmain "$@"\n'
        self.assertEqual(text.count(last), 1)
        told = '\necho "==> this is the other setup (restarted: ${NIX_CONFIG_SETUP_RESTARTED:-no})"'
        (package / "bin" / "setup").write_text(text.replace(last, told + last))
        (package / "bin" / "setup").chmod(0o755)
        return package

    def asked_for_the_pinned_tool(self):
        # By ".": the path of a checkout can hold what a flake reference cuts at.
        return [call for call in self.calls("nix eval") if call == "nix eval --raw .#setup"]

    def test_a_sync_that_pins_another_tool_finishes_the_run_as_that_one_with_the_same_arguments(self):
        self.upstream_commit("tool-pin", str(self.another_tool()))
        (self.checkout / "new-host.nix").write_text("{ }\n")
        before = self.git(self.origin, "rev-parse", "main")
        output = self.setup("-np", "-u", ME)
        self.assertEqual(output.count("Upstream changed the setup tool, restarting it"), 1)
        self.assertIn(f"    $ nix run '.#setup' -- -np -u {ME} --flake-dir {self.checkout}\n", output)
        self.assertIn("this is the other setup (restarted: 1)", output)
        self.assertEqual(len(self.calls("nix build")), 1)
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), before)
        self.assertEqual(self.git(self.checkout, "show", "HEAD:new-host.nix"), "{ }")

    def test_the_restarted_tool_works_in_the_same_checkout_whatever_way_it_was_named(self):
        self.upstream_commit("tool-pin", str(self.another_tool()))
        (self.checkout / "new-host.nix").write_text("{ }\n")
        output = self.setup("--flake-dir", "config", "-np", "-s", "-u", ME, directory=self.tmp)
        self.assertIn("this is the other setup", output)
        self.assertEqual(self.git(self.checkout, "show", "HEAD:new-host.nix"), "{ }")
        # Nor does the first tool leave its own programs on the PATH of the second.
        self.assertEqual(self.calls("activation-path"), [self.activation_path()])

    def test_a_restarted_tool_does_not_restart_again(self):
        self.upstream_commit("tool-pin", str(self.another_tool()))
        self.environment["NIX_CONFIG_SETUP_RESTARTED"] = "1"
        output = self.setup("-np", "-u", ME)
        self.assertNotIn("restarting it", output)
        self.assertEqual(self.calls("nix run"), [])
        self.assertEqual(len(self.calls("nix build")), 1)

    def test_the_pinned_tool_is_asked_for_only_after_a_sync_that_brought_commits(self):
        self.upstream_commit("upstream.nix", "{ }\n")
        # Started through a link, as from a result link or a profile: it is
        # still the tool the checkout pins.
        link = self.tmp / "result"
        link.symlink_to(PACKAGE)
        output = self.setup("-np", "-u", ME, program=link / "bin" / "setup")
        self.assertEqual(len(self.asked_for_the_pinned_tool()), 1)
        self.assertNotIn("restarting it", output)
        self.log.write_text("")
        self.setup("-np", "-u", ME)
        self.upstream_commit("another.nix", "{ }\n")
        self.setup("-n", "-u", ME)
        self.setup("--offline", "-u", ME)
        self.assertEqual(self.asked_for_the_pinned_tool(), [])

    def test_a_flake_that_does_not_export_the_tool_keeps_the_running_one(self):
        (self.fixture / "no-tool").touch()
        self.upstream_commit("upstream.nix", "{ }\n")
        output = self.setup("-np", "-u", ME)
        self.assertIn("config: this flake's setup package (nix eval .#setup) does not evaluate; going on with the setup that is running", output)
        self.assertNotIn("error: flake does not provide", output)
        self.assertEqual(len(self.calls("nix build")), 1)


class Git(SetupCase):
    def test_success_commits_the_whole_working_tree_and_pushes_it(self):
        (self.checkout / "new-host.nix").write_text("{ }\n")
        output = self.setup("-s", "-m", "deploy new host")
        self.assertEqual(self.git(self.checkout, "log", "-1", "--format=%s"), "deploy new host")
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), self.git(self.checkout, "rev-parse", "HEAD"))
        self.assertIn("$ git push", output)

    def test_default_message_names_the_host_and_no_push_keeps_the_commit_local(self):
        (self.checkout / "new-host.nix").write_text("{ }\n")
        before = self.git(self.origin, "rev-parse", "main")
        self.setup("-np")
        self.assertRegex(self.git(self.checkout, "log", "-1", "--format=%s"), r"^autosave \(here / \w+\)$")
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), before)

    def test_no_git_neither_syncs_nor_commits(self):
        self.upstream_commit("upstream.nix", "{ }\n")
        (self.checkout / "new-host.nix").write_text("{ }\n")
        head = self.git(self.checkout, "rev-parse", "HEAD")
        self.setup("-n")
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), head)
        self.assertFalse((self.checkout / "upstream.nix").exists())

    def test_sync_rebases_onto_upstream_and_keeps_uncommitted_work(self):
        self.upstream_commit("upstream.nix", "{ }\n")
        (self.checkout / "flake.nix").write_text("{ changed = true; }\n")
        (self.checkout / "untracked.nix").write_text("{ }\n")
        output = self.setup()
        self.assertIn("1 commit(s) behind upstream, rebasing", output)
        self.assertTrue((self.checkout / "upstream.nix").exists())
        self.assertEqual(self.git(self.checkout, "show", "HEAD:flake.nix"), "{ changed = true; }")
        self.assertEqual(self.git(self.checkout, "show", "HEAD:untracked.nix"), "{ }")
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), self.git(self.checkout, "rev-parse", "HEAD"))

    def test_a_conflicting_upstream_stops_before_builds_and_restores_the_work(self):
        self.upstream_commit("flake.nix", "{ upstream = true; }\n")
        (self.checkout / "flake.nix").write_text("{ local = true; }\n")
        self.git(self.checkout, "commit", "--quiet", "-am", "local")
        (self.checkout / "wip.nix").write_text("{ }\n")
        output = self.setup(status=1)
        self.assertIn("automatic rebase of config onto upstream failed", output)
        self.assertRegex(output, r"    \$ git -C \S+ rebase --abort\n")
        self.assertRegex(output, r"    \$ git -C \S+ stash pop\n")
        self.assertEqual(self.calls("nix build"), [])
        self.assertEqual(self.git(self.checkout, "log", "-1", "--format=%s"), "local")
        self.assertTrue((self.checkout / "wip.nix").exists())

    def test_uncommitted_work_that_no_longer_applies_stops_the_run_and_stays_in_the_stash(self):
        self.upstream_commit("flake.nix", "{ upstream = true; }\n")
        (self.checkout / "flake.nix").write_text("{ local = true; }\n")
        output = self.setup(status=1)
        self.assertIn("stashed changes could not be re-applied; the stash entry was kept", output)
        self.assertIn("setup: pre-sync WIP", self.git(self.checkout, "stash", "list"))
        self.assertEqual(self.calls("nix"), [])
        # The conflict it leaves is not autosaved by the next run either.
        self.assertIn("unresolved merge conflicts", self.setup(status=1))
        self.assertEqual(self.git(self.checkout, "log", "-1", "--format=%s"), "upstream flake.nix")

    def test_offline_commits_without_fetching_or_pushing(self):
        self.upstream_commit("upstream.nix", "{ }\n")
        (self.checkout / "new-host.nix").write_text("{ }\n")
        before = self.git(self.origin, "rev-parse", "main")
        self.setup("--offline")
        self.assertFalse((self.checkout / "upstream.nix").exists())
        self.assertEqual(self.git(self.checkout, "show", "HEAD:new-host.nix"), "{ }")
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), before)

    def test_a_branch_without_upstream_or_detached_is_committed_and_not_pushed(self):
        self.git(self.checkout, "checkout", "--quiet", "-b", "task")
        (self.checkout / "new-host.nix").write_text("{ }\n")
        output = self.setup()
        self.assertIn("no upstream configured for the current branch, skipping push", output)
        self.assertEqual(self.git(self.checkout, "show", "HEAD:new-host.nix"), "{ }")
        self.git(self.checkout, "checkout", "--quiet", "--detach")
        (self.checkout / "another-host.nix").write_text("{ }\n")
        output = self.setup()
        self.assertIn("detached HEAD, fetching only", output)
        self.assertIn("no upstream configured for the current branch, skipping push", output)
        self.assertEqual(self.git(self.checkout, "show", "HEAD:another-host.nix"), "{ }")

    def test_a_task_branch_started_from_the_upstream_is_synced_and_committed_but_not_pushed_into_it(self):
        self.git(self.checkout, "checkout", "--quiet", "-b", "task", "origin/main")
        self.upstream_commit("upstream.nix", "{ }\n")
        (self.checkout / "new-host.nix").write_text("{ }\n")
        output = self.setup("-s", "-u", ME)
        self.assertIn("the upstream of 'task' is origin/main, a branch of another name; not pushing", output)
        self.assertEqual(self.git(self.checkout, "show", "HEAD:new-host.nix"), "{ }")
        self.assertEqual(self.git(self.checkout, "show", "HEAD:upstream.nix"), "{ }")
        self.assertNotEqual(self.git(self.origin, "rev-parse", "main"), self.git(self.checkout, "rev-parse", "HEAD"))

    def test_a_branch_whose_upstream_is_gone_is_not_pushed_again(self):
        self.git(self.checkout, "checkout", "--quiet", "-b", "task")
        self.git(self.checkout, "push", "--quiet", "--set-upstream", "origin", "task")
        self.git(self.checkout, "push", "--quiet", "origin", "--delete", "task")
        self.git(self.checkout, "fetch", "--quiet", "--prune")
        (self.checkout / "new-host.nix").write_text("{ }\n")
        output = self.setup("-u", ME)
        self.assertIn("no upstream configured for the current branch, skipping push", output)
        self.assertEqual(self.git(self.origin, "branch", "--list", "task"), "")

    def test_a_failed_fetch_stops_before_the_builds_and_a_failed_push_fails_the_run(self):
        self.git(self.checkout, "remote", "set-url", "--push", "origin", str(self.tmp / "no-such-remote.git"))
        (self.checkout / "new-host.nix").write_text("{ }\n")
        output = self.setup("-u", ME, status=128)
        self.assertIn("Failed (exit 128) during: Committing and pushing", output)
        self.assertEqual(self.git(self.checkout, "show", "HEAD:new-host.nix"), "{ }")
        self.git(self.checkout, "remote", "set-url", "origin", str(self.tmp / "no-such-remote.git"))
        self.log.write_text("")
        output = self.setup("-u", ME, status=1)
        self.assertIn("failed to fetch config from origin", output)
        self.assertIn("Failed (exit 1) during: Syncing config (main) with origin", output)
        self.assertEqual(self.calls("nix"), [])
        self.git(self.checkout, "checkout", "--quiet", "--detach")
        output = self.setup("-u", ME, status=1)
        self.assertIn("Failed (exit 1) during: Syncing config with upstream", output)
        self.assertEqual(self.calls("nix"), [])

    def test_sync_does_not_pop_a_stash_it_did_not_push(self):
        (self.checkout / "flake.nix").write_text("{ abandoned-experiment = true; }\n")
        self.git(self.checkout, "stash", "push", "--quiet", "-m", "my old experiment")
        # Changes that git status reports and git stash cannot save: inside an
        # embedded repository.
        inner = self.checkout / "vendored"
        self.git(self.tmp, "init", "--quiet", "--initial-branch=main", str(inner))
        (inner / "file").write_text("one\n")
        self.git(inner, "add", ".")
        self.git(inner, "commit", "--quiet", "-m", "inner")
        self.git(self.checkout, "add", "vendored")
        self.git(self.checkout, "commit", "--quiet", "-m", "embed")
        self.git(self.checkout, "push", "--quiet")
        (inner / "file").write_text("two\n")
        self.assertNotEqual(self.git(self.checkout, "status", "--porcelain"), "")
        self.upstream_commit("upstream.nix", "{ }\n")
        output = self.setup("-np")
        self.assertIn("1 commit(s) behind upstream, rebasing", output)
        self.assertEqual(self.git(self.checkout, "show", "HEAD:flake.nix"), "{ }")
        self.assertIn("my old experiment", self.git(self.checkout, "stash", "list"))

    def test_unresolved_conflicts_stop_every_mode_before_anything_is_staged(self):
        self.upstream_commit("flake.nix", "{ upstream = true; }\n")
        (self.checkout / "flake.nix").write_text("{ local = true; }\n")
        self.git(self.checkout, "commit", "--quiet", "-am", "local")
        merge = subprocess.run(["git", "-C", str(self.checkout), "pull", "--quiet", "--no-rebase"],
                               env=self.environment, capture_output=True, text=True)
        self.assertNotEqual(merge.returncode, 0)
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "UU flake.nix")
        for arguments in (("--list",), ("-n",), ()):
            output = self.setup(*arguments, status=1)
            self.assertIn("unresolved merge conflicts", output)
            self.assertIn("    flake.nix", output)
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "UU flake.nix")
        self.assertEqual(self.calls(), [])

    def test_an_added_private_key_stops_the_autosave_without_printing_it(self):
        (self.checkout / ".gitattributes").write_text("*.age binary\n")
        self.git(self.checkout, "add", ".gitattributes")
        self.git(self.checkout, "commit", "--quiet", "-m", "attributes")
        for name, content in (
            ("identity.txt", f"# created: today\n{AGE_KEY}\n"),
            ("new-master.age", f"# created: today\n{AGE_KEY}\n"),
            ("id_ed25519", PEM_KEY),
            ("token.env", f"GH_TOKEN={GITHUB_TOKENS[0]}\n"),
            ("fine-grained.env", f"GH_TOKEN={GITHUB_TOKENS[1]}\n"),
        ):
            leak = self.checkout / "docs" / name
            leak.parent.mkdir(exist_ok=True)
            leak.write_text(content)
            head = self.git(self.checkout, "rev-parse", "HEAD")
            for verbosity in ((), ("-v",)):
                output = self.setup("-np", *verbosity, status=1)
                self.assertIn("looks like a private key", output)
                self.assertIn(f"    docs/{name}", output)
                for line in content.splitlines():
                    if "KEY" in line or "TOKEN" in line:
                        self.assertNotIn(line.split("=")[-1], output)
            self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), head)
            self.git(self.checkout, "rm", "--quiet", "--cached", f"docs/{name}")
            leak.unlink()

    def test_a_private_key_is_found_beside_binary_files_in_the_same_autosave(self):
        (self.checkout / ".gitattributes").write_text("*.age binary\n")
        self.git(self.checkout, "add", ".gitattributes")
        self.git(self.checkout, "commit", "--quiet", "-m", "attributes")
        rekeyed = self.checkout / "secrets" / "rekeyed" / "here-me"
        rekeyed.mkdir(parents=True)
        ciphertext = b"age-encryption.org/v1\n-> X25519 c29tZSByZWNpcGllbnQ\n--- bWFj\n\x9e\x00\xf3\x81 payload\n"
        (rekeyed / "0123456789abcdef-token.age").write_bytes(ciphertext)
        (self.checkout / "picture.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\n")
        head = self.git(self.checkout, "rev-parse", "HEAD")
        for name in ("new-master.age", "identity.txt", "zz-last.txt"):
            (self.checkout / name).write_text(f"# created: today\n{AGE_KEY}\n")
            output = self.setup("-np", "-u", ME, status=1)
            self.assertIn("looks like a private key", output)
            self.assertIn(f"    {name}\n", output)
            self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), head)
            self.git(self.checkout, "rm", "--quiet", "--cached", name)
            (self.checkout / name).unlink()
        # Binary files alone are no reason to refuse.
        self.setup("-np", "-u", ME)
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")

    def test_text_that_only_mentions_key_formats_is_committed(self):
        (self.checkout / "notes.md").write_text(textwrap.dedent("""\
            An age identity starts with `AGE-SECRET-KEY-1`, a token with `ghp_`.
            The public half looks like age1dt4ve78p7spgxdvg2sh8frn0ewlgu3yrk6hjew2qfltyqxnvsq0sed4ldf.
            """))
        self.setup("-np")
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")


if __name__ == "__main__":
    unittest.main()
