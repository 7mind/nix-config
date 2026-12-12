"""Manage an age-plugin-tpm enrollment without changing the password backup."""

import errno
import fcntl
import os
import re
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path


_IDENTITY = "tpm-identity.txt"
_CIPHERTEXT = "master-key.age"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_MAX_BYTES = 128 * 1024  # Both age files hold one small identity, not bulk data.


class TpmError(RuntimeError):
    """The selected TPM enrollment cannot be used or changed safely."""


def default_directory() -> Path:
    return Path.home() / ".age"


def _absolute(path: Path) -> Path:
    if ".." in path.parts:
        raise TpmError("TPM paths must not contain '..'")
    return Path("/").joinpath(*path.absolute().parts[1:])


@contextmanager
def _opened(fd):
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _directory(path: Path):
    # Walk with openat rather than resolve: symlinks in ancestors are unsafe too,
    # and renaming an ancestor must not redirect later operations.
    fd = os.open("/", _DIR_FLAGS)
    try:
        for part in _absolute(path).parts[1:]:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _safe_owned(info):
    return info.st_uid == os.geteuid() and not info.st_mode & 0o022


def _read(directory, name, *, state=False):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (state and not _safe_owned(info)):
            raise TpmError("unsafe file in TPM enrollment" if state else "backup must be a regular file")
        data = source.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise TpmError("TPM identity or ciphertext is unexpectedly large")
    return data


def _check_tpm_identity(blob):
    keys = [line for line in blob.splitlines() if line and not line.startswith(b"#")]
    if len(keys) != 1 or not re.fullmatch(rb"AGE-PLUGIN-TPM-1[A-Z0-9]+", keys[0]):
        raise TpmError("enrollment must contain exactly one age-plugin-tpm identity")


def _pair(directory):
    def read_if_present(name):
        try:
            return _read(directory, name, state=True)
        except FileNotFoundError:
            return None

    identity, ciphertext = read_if_present(_IDENTITY), read_if_present(_CIPHERTEXT)
    if identity is None and ciphertext is None:
        return None
    if identity is None or ciphertext is None:
        raise TpmError("incomplete TPM enrollment; restore the pair or select a new directory")
    _check_tpm_identity(identity)
    return identity, ciphertext


def _run(args, error, data=b"", *, pass_fds=()):
    # Child output can include key material in error messages (e.g. parse
    # errors). Never relay it. Age's password and PIN UI uses /dev/tty.
    env = os.environ.copy()
    env.pop("AGEDEBUG", None)
    env.pop("_AGE_TPM_SIMULATOR", None)
    result = subprocess.run(args, input=data, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env=env, pass_fds=pass_fds)
    if result.returncode or not 0 < len(result.stdout) <= _MAX_BYTES:
        raise TpmError(error)
    return result.stdout


def _check_master(master, expected):
    if not re.fullmatch(r"age1[a-z0-9]+", expected):
        raise TpmError("expected recipient must be a native age public key")
    recipients = _run(["age-keygen", "-y"], "could not derive the master age recipient", master)
    if recipients.splitlines() != [expected.encode("ascii")]:
        raise TpmError("master identity does not contain exactly the expected age recipient")


def _unseal(identity, ciphertext):
    # age takes the plugin identity from a file and ciphertext from stdin.
    # Pass a pinned in-memory file for the former; never pass key bytes in argv.
    with os.fdopen(os.memfd_create("secretctl-tpm-identity"), "w+b") as sealed:
        sealed.write(identity)
        sealed.seek(0)
        fd = sealed.fileno()
        return _run(["age", "-d", "-i", f"/proc/self/fd/{fd}"],
                    "TPM unseal failed; check the enrollment and TPM access", ciphertext,
                    pass_fds=(fd,))


def _locked(directory, *, exclusive=False):
    if not _safe_owned(os.fstat(directory)):
        raise TpmError("TPM enrollment directory must be owned by you and not writable by others")
    try:
        fcntl.flock(directory, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        raise TpmError("TPM enrollment is in use by another process") from exc


def _read_master(directory):
    with _directory(directory) as fd:
        _locked(fd)
        pair = _pair(fd)
        if pair is None:
            raise TpmError("TPM enrollment not found")
        return _unseal(*pair)


def _ensure_absent(directory, name):
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise FileExistsError(f"refusing to overwrite {name}")


def _write_new(directory, name, data, *, durable=False):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            if durable:
                out.flush()
                os.fsync(fd)
    except BaseException:
        os.unlink(name, dir_fd=directory)
        raise


def unlock(directory: Path, destination: Path):
    """Unseal to a new mode-0600 file in the caller's private runtime directory."""
    _require_linux()
    destination = _absolute(destination)
    with _directory(destination.parent) as parent:
        info = os.fstat(parent)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise TpmError("unlock destination must be in your mode-0700 runtime directory")
        _ensure_absent(parent, destination.name)
        _write_new(parent, destination.name, _read_master(directory))


def _install(directory, identity, ciphertext, *, replacing):
    # The pending files contain only TPM-sealed or encrypted data. Keep them in
    # a private directory on the same filesystem for atomic publication.
    publishing = {}
    try:
        with tempfile.TemporaryDirectory(prefix=".secretctl-", dir=f"/proc/self/fd/{directory}") as scratch:
            with _opened(os.open(Path(scratch).name, _DIR_FLAGS, dir_fd=directory)) as staging:
                _write_new(staging, _CIPHERTEXT, ciphertext, durable=True)
                if replacing:
                    os.replace(_CIPHERTEXT, _CIPHERTEXT, src_dir_fd=staging, dst_dir_fd=directory)
                    return
                _write_new(staging, _IDENTITY, identity, durable=True)
                for name in (_IDENTITY, _CIPHERTEXT):
                    publishing[name] = os.stat(name, dir_fd=staging, follow_symlinks=False)
                    os.link(name, name, src_dir_fd=staging, dst_dir_fd=directory, follow_symlinks=False)
    except BaseException:
        # A link may have completed just before cancellation. Remove only our
        # own links, never something that predated them or was racing us.
        for name, pending in reversed(publishing.items()):
            try:
                published = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if os.path.samestat(published, pending):
                os.unlink(name, dir_fd=directory)
        raise


def _prepare(args, directory, identity):
    backup = _absolute(args.backup)
    if backup.parent == directory and backup.name in (_IDENTITY, _CIPHERTEXT):
        raise TpmError("backup must not be one of the TPM enrollment files")
    with _directory(backup.parent) as parent:
        data = _read(parent, backup.name)
    master = _run(["age", "-d"], "backup decryption failed; check the passphrase and terminal", data)
    _check_master(master, args.expected_recipient)

    if identity is None:
        identity = _run(["age-plugin-tpm", "--generate", "-o", "-"], "TPM identity generation failed")
        _check_tpm_identity(identity)
    recipient = _run(["age-plugin-tpm", "--convert"], "could not derive the TPM recipient", identity).strip()
    if not re.fullmatch(rb"age1(?:tpm|tag)1[a-z0-9]+", recipient):
        raise TpmError("age-plugin-tpm returned an unexpected recipient")
    ciphertext = _run(["age", "-r", recipient.decode("ascii")], "TPM encryption failed", master)
    if _unseal(identity, ciphertext) != master:
        raise TpmError("TPM round trip did not recover the original master identity")
    return identity, ciphertext


def _enroll(args):
    _require_linux()
    directory = _absolute(args.tpm_dir)
    if directory == Path("/"):
        raise TpmError("refusing to use / for TPM enrollment")
    with _directory(directory.parent) as parent:
        try:
            fd = os.open(directory.name, _DIR_FLAGS, dir_fd=parent)
        except FileNotFoundError:
            identity, ciphertext = _prepare(args, directory, None)
            os.mkdir(directory.name, mode=0o700, dir_fd=parent)
            try:
                with _opened(os.open(directory.name, _DIR_FLAGS, dir_fd=parent)) as fd:
                    _locked(fd, exclusive=True)
                    _install(fd, identity, ciphertext, replacing=False)
            except BaseException:
                # Best effort for our empty directory; never remove others' files.
                try:
                    os.rmdir(directory.name, dir_fd=parent)
                except OSError as cleanup:
                    if cleanup.errno not in (errno.ENOENT, errno.ENOTEMPTY):
                        raise
                raise
        else:
            with _opened(fd):
                _locked(fd, exclusive=True)
                pair = _pair(fd)
                if pair and not args.replace:
                    raise TpmError("TPM enrollment already exists; use --replace to replace its ciphertext")
                identity, ciphertext = _prepare(args, directory, pair[0] if pair else None)
                _install(fd, identity, ciphertext, replacing=pair is not None)


def _verify(args):
    _require_linux()
    _check_master(_read_master(args.tpm_dir), args.expected_recipient)


def _require_linux():
    if not hasattr(os, "memfd_create"):
        raise TpmError("TPM enrollment and unlock require Linux")
    if os.environ.get("_AGE_TPM_SIMULATOR"):
        raise TpmError("refusing the insecure age-plugin-tpm test simulator")


def add_command(subparsers):
    command = subparsers.add_parser("tpm", help="manage local TPM enrollment")
    actions = command.add_subparsers(dest="tpm_action", required=True)
    for name, handler in (("enroll", _enroll), ("verify", _verify)):
        action = actions.add_parser(name)
        action.add_argument("--expected-recipient", required=True, metavar="AGE1")
        action.add_argument("--tpm-dir", type=Path, default=default_directory(), metavar="PATH")
        action.set_defaults(handler=handler)
        if name == "enroll":
            action.add_argument("--backup", type=Path, required=True, metavar="PATH")
            action.add_argument("--replace", action="store_true", help="reuse the existing TPM identity")
