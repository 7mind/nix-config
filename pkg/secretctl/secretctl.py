#!/usr/bin/env python3
import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile

import tpm


DUMMY_DEPLOYMENT_RECIPIENT = "age1qyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqs3290gq"


class SecretError(Exception):
    pass


class Interrupted(BaseException):
    def __init__(self, signum):
        self.signum = signum


def interrupt(signum, _frame):
    raise Interrupted(signum)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run(command: list[str], *, cwd=None, capture=True, what):
    result = subprocess.run(command, cwd=cwd, stdout=subprocess.PIPE if capture else None)
    if result.returncode:
        raise SecretError(f"{what} failed (status {result.returncode})")
    return result.stdout


def age_command(command: list[str], *, what: str, data: bytes | None) -> bytes:
    env = {name: value for name, value in os.environ.items() if name not in {"AGEDEBUG", "_AGE_TPM_SIMULATOR"}}
    result = subprocess.run(command, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
    if result.returncode:
        raise SecretError(f"{what} failed (status {result.returncode})")
    return result.stdout


@dataclass(frozen=True)
class Checkout:
    root: Path
    nix_args: tuple[str, ...]

    def evaluate(self, attr: str):
        raw = run(["nix", "eval", "--json", ".#" + attr, *self.nix_args], cwd=self.root, what="Nix evaluation")
        try:
            return json.loads(raw)
        except ValueError as error:
            raise SecretError("Nix did not return valid JSON") from error

    def path(self, value: str) -> Path:
        relative = PurePosixPath(value)
        if relative.is_absolute() or not relative.parts or relative.as_posix() != value or ".." in relative.parts:
            raise SecretError(f"expected a normalized checkout-relative path: {value!r}")
        path = self.root.joinpath(*relative.parts)
        if path.resolve() != path:
            raise SecretError(f"refusing a symlink in checkout path: {value!r}")
        return path

    def stage(self, paths: list[Path]):
        for path in paths:
            root = Path(os.fsdecode(run(["git", "rev-parse", "--show-toplevel"], cwd=path.parent,
                                        what="find Git root").rstrip(b"\n"))).resolve()
            if not root.is_relative_to(self.root):
                raise SecretError(f"Git root for {path.name} is outside the selected checkout")
            run(["git", "add", "--", str(path.relative_to(root))], cwd=root, what="stage ciphertext")

    @contextmanager
    def lock(self):
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise SecretError("another secretctl operation is using this checkout") from error
            yield
        finally:
            os.close(fd)


def is_native_recipient(value) -> bool:
    bech32 = r"[023456789acdefghjklmnpqrstuvwxyz]"
    return isinstance(value, str) and re.fullmatch(rf"age1(?:{bech32}{{58}}|pq1{bech32}{{1952}})", value) is not None


def master_recipients(values) -> tuple[str, ...]:
    if not isinstance(values, list) or not values or not all(map(is_native_recipient, values)):
        raise SecretError("expected a nonempty list of native age master recipients")
    return tuple(dict.fromkeys(values))


def deployment_recipient(value) -> str:
    if not isinstance(value, str) or not (
        re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]+={0,3}", value)
        or is_native_recipient(value)
    ) or value == DUMMY_DEPLOYMENT_RECIPIENT:
        raise SecretError("expected a configured native age or SSH ed25519 deployment recipient")
    return value


@dataclass(frozen=True)
class RekeyFile:
    source: Path
    source_digest: str
    destination: Path


@dataclass(frozen=True)
class RekeyPlan:
    recipient: str
    masters: tuple[str, ...]
    files: tuple[RekeyFile, ...]

    @classmethod
    def load(cls, checkout: Checkout, target: str, names: list[str]):
        selector = ".".join(json.dumps(name) for name in names)
        manifest = checkout.evaluate(f"secretctlTargets.{target}.{selector}")
        try:
            recipient = deployment_recipient(manifest["hostPubkey"])
            masters = master_recipients(manifest["masterRecipients"])
            storage = checkout.path(manifest["storageDir"])
            files = {}
            for item in manifest["files"]:
                source = checkout.path(item["source"])
                source_digest = item["sourceDigest"]
                name = item["destination"]
                if (not re.fullmatch(r"[0-9a-f]{64}", source_digest)
                        or not re.fullmatch(r"[0-9a-f]{32}-[a-zA-Z0-9_.-]+\.age", name)
                        or source.suffix != ".age" or source.is_relative_to(storage)):
                    raise SecretError("invalid source or destination in rekey manifest")
                path = checkout.path(str((storage / name).relative_to(checkout.root)))
                entry = RekeyFile(source, source_digest, path)
                if path in files and files[path] != entry:
                    raise SecretError(f"multiple sources for destination {path.name}")
                files[path] = entry
        except (KeyError, TypeError) as error:
            raise SecretError("invalid rekey manifest") from error
        return cls(recipient, masters, tuple(files.values()))


def workspace():
    # Linux's identity/editor workspace is in shared memory rather than the checkout.
    return tempfile.TemporaryDirectory(prefix="secretctl-", dir="/dev/shm" if sys.platform == "linux" else "/tmp")


@contextmanager
def identity(args, allowed: tuple[str, ...], checkout: Checkout):
    with workspace() as work:
        if args.identity is not None:
            path = args.identity.resolve(strict=True)
            if path.is_relative_to(checkout.root) or path.is_relative_to(Path("/nix/store")):
                raise SecretError("a plaintext identity must be outside the checkout and Nix store")
            mode = path.stat().st_mode
            if not stat.S_ISREG(mode) or mode & 0o077:
                raise SecretError("the identity must be a regular file with no group or other permissions")
            print(f"Using identity file: {str(path)!r}", file=sys.stderr)
        else:
            path = Path(work) / "identity"
            if args.password_key is not None:
                backup = args.password_key.resolve(strict=True)
                print(f"Using password backup: {str(backup)!r}", file=sys.stderr)
                plaintext = age_command(["age", "--decrypt", str(backup)], what="unlock password backup", data=None)
                private_write(path, plaintext)
            elif args.tpm_dir is not None:
                directory = args.tpm_dir.absolute()
                print(f"Using TPM enrollment: {str(directory)!r}", file=sys.stderr)
                tpm.unlock(directory, path)
            else:
                if sys.platform != "linux":
                    raise SecretError("select an identity with --identity or --password-key on this platform")
                directory = tpm.default_directory()
                print(f"Using default TPM enrollment: {str(directory)!r}", file=sys.stderr)
                try:
                    tpm.unlock(directory, path)
                except (tpm.TpmError, OSError) as error:
                    raise SecretError(f"default TPM unlock failed: {error}; select another identity explicitly "
                                      "with --identity, --tpm-dir or --password-key") from error
        # Do not let age try extra identities from a multi-key file.
        text = path.read_text(encoding="ascii")
        keys = [line for line in text.splitlines() if line.strip() and not line.startswith("#")]
        if len(keys) != 1 or not keys[0].startswith(("AGE-SECRET-KEY-1", "AGE-SECRET-KEY-PQ-1")):
            raise SecretError("expected exactly one native age master identity")
        if args.identity is not None:
            # Use a private snapshot so the key checked is the one passed to age.
            path = Path(work) / "identity"
            private_write(path, text.encode("ascii"))
        public = age_command(["age-keygen", "-y", str(path)], what="derive master recipient", data=None).decode("ascii").strip()
        if public not in allowed:
            raise SecretError("the unlocked identity is not a declared master recipient for this target")
        print(f"Verified master recipient SHA-256: {digest(public.encode())}", file=sys.stderr)
        yield path


def private_write(path: Path, data: bytes):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


def deploy_ciphertext(data: bytes, recipients: tuple[str, ...]) -> bytes:
    args = [argument for recipient in recipients for argument in ("-r", recipient)]
    return age_command(["age", "--encrypt", *args], data=data, what="encrypt ciphertext")


def decrypt_ciphertext(data: bytes, key: Path, description: str) -> bytes:
    return age_command(["age", "--decrypt", "-i", str(key)], data=data, what=f"decrypt {description}")


def publish(destination: Path, encrypted: bytes):
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".secretctl-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(encrypted)
            stream.close()
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)


def checkout_from(args) -> Checkout:
    root = args.flake_dir.resolve(strict=True)
    if not (root / "flake.nix").is_file():
        raise SecretError(f"no flake.nix in {root}")
    flags = ["--no-write-lock-file"]
    if args.offline:
        flags.append("--offline")
    for name, ref in args.override_input:
        flags.extend(["--override-input", name, ref])
    return Checkout(root, tuple(flags))


def plan_from(args, checkout: Checkout) -> RekeyPlan:
    names = [args.target] + ([args.user] if args.scope == "user" else [])
    if any(not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.@-]*", name) for name in names):
        raise SecretError("invalid target or user name")
    return RekeyPlan.load(checkout, args.scope, names)


def plan_rekey(args):
    checkout = checkout_from(args)
    plan = plan_from(args, checkout)
    print(f"Deployment recipient SHA-256: {digest(plan.recipient.encode())}")
    for master in plan.masters:
        print(f"Master recipient SHA-256: {digest(master.encode())}")
    for item in plan.files:
        print(f"{item.source.relative_to(checkout.root)} -> {item.destination.relative_to(checkout.root)}")


def rekey(args):
    checkout = checkout_from(args)
    with checkout.lock():
        plan = plan_from(args, checkout)
        pending = [item for item in plan.files if args.force or not item.destination.is_file()]
        if not pending:
            print("No missing ciphertext; use --force to regenerate existing files.")
            return
        replacement = []
        with identity(args, plan.masters, checkout) as key:
            for item in pending:
                # Refuse a stale evaluated digest instead of putting new bytes under an old name.
                encrypted = item.source.read_bytes()
                if digest(encrypted) != item.source_digest:
                    raise SecretError(f"source changed since Nix evaluation: {item.source.relative_to(checkout.root)}")
                plaintext = decrypt_ciphertext(encrypted, key, str(item.source.relative_to(checkout.root)))
                replacement.append((item.destination, deploy_ciphertext(plaintext, (plan.recipient,))))
        published = []
        try:
            for path, encrypted in replacement:
                publish(path, encrypted)
                published.append(path)
                print(f"Rekeyed {path.relative_to(checkout.root)}")
        except (OSError, Interrupted, KeyboardInterrupt):
            if published:
                print("Only some ciphertext was published; no staging was attempted.", file=sys.stderr)
            raise
        if args.stage:
            checkout.stage(published)


def matching_source_policy(checkout: Checkout, source: Path, policies: dict):
    matches = [(len(path.parts), values) for prefix, values in policies.items()
               if source.is_relative_to(path := checkout.path(prefix))]
    return max(matches, key=lambda match: match[0])[1] if matches else None


def source_recipients(checkout: Checkout, source: Path) -> tuple[str, ...]:
    policies = checkout.evaluate("secretctlPolicy.sourceRecipients")
    if not isinstance(policies, dict):
        raise SecretError("source recipient policy must be a path-to-recipients attribute set")
    recipients = matching_source_policy(checkout, source, policies)
    if recipients is None:
        raise SecretError("no recipient policy declared for this source path")
    return master_recipients(recipients)


def audit_fingerprints(values) -> str:
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise SecretError("audit recipients must be a list of public strings")
    return ", ".join(sorted({digest(value.encode())[:12] for value in values
                             if value not in {"", "age", DUMMY_DEPLOYMENT_RECIPIENT}})) or "—"


@dataclass(frozen=True)
class AuditBinding:
    name: str
    target: str
    kind: str
    user: str | None
    source: str | None
    externalSource: bool
    enabled: bool
    intermediary: bool
    masters: list[str]
    recipient: str | None

    def row(self, checkout: Checkout, policies: dict) -> tuple[str, ...]:
        if self.source is None:
            source = "external" if self.externalSource else "—"
            source_policy = "—"
        else:
            source = self.source
            recipients = matching_source_policy(checkout, checkout.path(source), policies)
            source_policy = "missing" if recipients is None else audit_fingerprints(recipients)
        state = "disabled" if not self.enabled else "intermediary" if self.intermediary else "configured"
        deployment = audit_fingerprints([self.recipient] if self.recipient is not None else [])
        return (source, self.name, f"{self.kind} {self.target}", self.user or "—", source_policy,
                audit_fingerprints(self.masters), deployment, state)


def print_audit(rows: list[tuple[str, ...]]):
    if not rows:
        print("No configured age secret bindings found.")
        return
    headers = ("SOURCE", "SECRET", "TARGET", "USER", "SOURCE POLICY", "REKEY MASTER", "DEPLOY RECIPIENT", "STATE")
    cells = [tuple("".join(c if c.isprintable() else repr(c)[1:-1] for c in value) for value in row)
             for row in sorted(rows)]
    widths = [max(map(len, column)) for column in zip(headers, *cells)]
    print(" | ".join(value.ljust(width) for value, width in zip(headers, widths)))
    print("-+-".join("-" * width for width in widths))
    for row in cells:
        print(" | ".join(value.ljust(width) for value, width in zip(row, widths)))
    print("Public recipient fingerprints shown as the first 12 hex digits of SHA-256.")


def audit(args):
    default_checkout = checkout_from(args)
    checkout = Checkout(default_checkout.root,
                        (*default_checkout.nix_args, "--option", "allow-import-from-derivation", "false"))
    targets = checkout.evaluate("secretctlAudit.targets")
    policies = checkout.evaluate("secretctlAudit.sourceRecipients")
    if not isinstance(targets, dict) or not isinstance(policies, dict):
        raise SecretError("invalid secretctl audit manifest")
    rows = []
    failed = []
    for kind in ("nixos", "darwin", "home"):
        names = targets.get(kind)
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise SecretError(f"invalid audit target list: {kind}")
        for name in names:
            try:
                entries = checkout.evaluate(f"secretctlAudit.{kind}.{json.dumps(name)}")
                if not isinstance(entries, list):
                    raise SecretError("expected a list of bindings")
                rows.extend(AuditBinding(**entry).row(checkout, policies) for entry in entries)
            except (SecretError, OSError, TypeError) as error:
                failed.append(f"{kind} {name}")
                print(f"secretctl: could not audit {kind} {name!r}: {error}", file=sys.stderr)
    print_audit(rows)
    if failed:
        raise SecretError(f"audit incomplete: {len(failed)} target(s) could not be fully evaluated")


def modify_source(args):
    checkout = checkout_from(args)
    with checkout.lock():
        source = checkout.path(args.source)
        if source.suffix != ".age":
            raise SecretError("expected an age ciphertext source (.age)")
        recipients = source_recipients(checkout, source)
        original = source.read_bytes() if source.exists() else None
        if original is None and args.command != "edit":
            raise SecretError("recipient changes require an existing source file")
        if original is not None:
            allowed = recipients if args.command == "edit" else master_recipients(args.from_recipient)
            with identity(args, allowed, checkout) as key:
                plaintext = decrypt_ciphertext(original, key, args.source)
        else:
            plaintext = b""
        if args.command == "edit":
            editor = shlex.split(os.environ.get("VISUAL") or os.environ.get("EDITOR") or "")
            if not editor:
                raise SecretError("set VISUAL or EDITOR to an editor suitable for secrets")
            if Path(editor[0]).name in {"vi", "vim", "nvim"}:
                editor.extend(["-n", "-i", "NONE", "--cmd", "set nobackup nowritebackup noundofile nomodeline"])
            with workspace() as work:
                plain = Path(work) / "secret"
                private_write(plain, plaintext)
                run([*editor, str(plain)], capture=False, what="editor")
                edited = plain.read_bytes()
            if original is not None and edited == plaintext:
                return
            plaintext = edited
        encrypted = deploy_ciphertext(plaintext, recipients)
        if (source.read_bytes() if source.exists() else None) != original:
            raise SecretError("source changed while editing; refusing to overwrite it")
        publish(source, encrypted)
        if args.stage:
            checkout.stage([source])


def add_identity_flags(parser):
    methods = parser.add_mutually_exclusive_group()
    methods.add_argument("--identity", type=Path, help="existing native age identity outside the checkout")
    methods.add_argument("--tpm-dir", type=Path, help="existing TPM enrollment directory (default: ~/.age on Linux)")
    methods.add_argument("--password-key", type=Path, help="explicitly unlock the password-protected backup")


def main(argv):
    cli = argparse.ArgumentParser(prog="secretctl", description="Operate on explicitly scoped age secrets in a Nix configuration flake")
    cli.add_argument("--flake-dir", type=Path, default=Path(os.environ.get("NIX_CONFIG_FLAKE_DIR", ".")))
    cli.add_argument("--offline", action="store_true", help="pass --offline to Nix")
    cli.add_argument("--override-input", action="append", nargs=2, default=[], metavar=("INPUT", "REF"))
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("audit", help="list configured age bindings and public recipient fingerprints").set_defaults(handler=audit)
    plan = commands.add_parser("plan", help="show rekey paths and recipient fingerprints without unlocking")
    plan_commands = plan.add_subparsers(required=True)
    for parent, action, callback in [(plan_commands, "rekey", plan_rekey), (commands, "rekey", rekey)]:
        targets = parent.add_parser(action, help="rekey one host, native home, or additional user target").add_subparsers(
            dest="scope", required=True)
        for kind in ("host", "home", "user"):
            target = targets.add_parser(kind)
            target.add_argument("target", metavar="PROFILE" if kind == "home" else "HOST")
            if kind == "user":
                target.add_argument("user", metavar="USER")
            if callback is rekey:
                add_identity_flags(target)
                target.add_argument("--force", action="store_true", help="regenerate even existing destination files")
                target.add_argument("--stage", action="store_true", help="stage only ciphertext written by this command")
            target.set_defaults(handler=callback)
    edit = commands.add_parser("edit", help="edit one source using the flake's declared recipients")
    recipients = commands.add_parser("recipients", help="re-encrypt a source after changing its declared recipients")
    change = recipients.add_subparsers(required=True).add_parser("set")
    change.add_argument("--from-recipient", required=True, action="append", help="previous master recipient for the supplied identity")
    for operation in (edit, change):
        operation.add_argument("source", metavar="SECRET.age")
        add_identity_flags(operation)
        operation.add_argument("--stage", action="store_true")
        operation.set_defaults(handler=modify_source)
    tpm.add_command(commands)
    args = cli.parse_args(argv)
    try:
        args.handler(args)
    except (SecretError, tpm.TpmError, OSError, UnicodeError) as error:
        print(f"secretctl: {error}", file=sys.stderr)
        return 1
    except (Interrupted, KeyboardInterrupt) as error:
        print("secretctl: interrupted", file=sys.stderr)
        return 128 + (error.signum if isinstance(error, Interrupted) else signal.SIGINT)
    return 0


if __name__ == "__main__":
    for signum in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(signum, interrupt)
    sys.exit(main(sys.argv[1:]))
