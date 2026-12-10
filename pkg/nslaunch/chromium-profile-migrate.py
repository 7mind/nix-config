#!/usr/bin/env python3
"""Copy an offline Chromium-based app profile without replacing a destination."""

import argparse
from contextlib import contextmanager, ExitStack
import ctypes
import fcntl
import os
from pathlib import Path
import shutil
import stat
import tempfile


LAUNCHER_LOCK = ".isolated-instance.lock"
CHROMIUM_LOCK = "SingletonLock"
INSTANCE_FILES = {LAUNCHER_LOCK, CHROMIUM_LOCK, "SingletonCookie", "SingletonSocket", "DevToolsActivePort"}
# O_NOATIME avoids even access-time changes when reading this desktop-owned profile.
READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOATIME
DIRECTORY_FLAGS = READ_FLAGS | os.O_DIRECTORY
AT_FDCWD = -100
RENAME_NOREPLACE = 1


def require_real_directory(path):
    if path.anchor != "/" or ".." in path.parts:
        raise ValueError(f"Expected a canonical absolute directory: {path}")
    for directory in (*reversed(path.parents), path):
        if not stat.S_ISDIR(directory.lstat().st_mode):
            raise ValueError(f"Expected a real directory, without symlinks: {directory}")


def entry_exists(path, *, dir_fd=None):
    try:
        os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


@contextmanager
def regular_reader(directory, name):
    if not stat.S_ISREG(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
        raise ValueError(f"Not a regular file: {name}")
    with os.fdopen(os.open(name, READ_FLAGS, dir_fd=directory), "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError(f"Not a regular file: {name}")
        yield file


def copy_directory(source, destination, *, top=False):
    with os.scandir(source) as entries:
        for entry in entries:
            if top and entry.name in INSTANCE_FILES:
                continue
            target = destination / entry.name
            if entry.is_dir(follow_symlinks=False):
                child = os.open(entry.name, DIRECTORY_FLAGS, dir_fd=source)
                try:
                    target.mkdir(mode=0o700)
                    copy_directory(child, target)
                finally:
                    os.close(child)
            elif entry.is_file(follow_symlinks=False):
                with regular_reader(source, entry.name) as src, target.open("xb") as dst:
                    metadata = os.fstat(src.fileno())
                    shutil.copyfileobj(src, dst)
                os.utime(target, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
            else:
                raise ValueError(f"Profile contains a symlink or special file: {entry.name}")


def publish(staging, destination):
    # A plain rename can overwrite an empty directory created after preflight.
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as error:
        raise ValueError("Linux libc renameat2 is required for no-replacement publication") from error
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(AT_FDCWD, os.fsencode(staging), AT_FDCWD, os.fsencode(destination), RENAME_NOREPLACE) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)


def migrate(source, destination):
    if not source.is_absolute() or not destination.is_absolute():
        raise ValueError("Source and destination must be explicit absolute paths")
    require_real_directory(source)
    parent = destination.parent
    require_real_directory(parent)
    if source in destination.parents:
        raise ValueError("Destination must not be inside the source profile")
    if entry_exists(destination):
        raise ValueError(f"Destination already exists: {destination}")
    parent_info = parent.stat()
    if parent_info.st_uid != os.geteuid() or parent_info.st_mode & 0o077:
        raise ValueError(f"Destination parent must be private and owned by the invoking user: {parent}")

    with ExitStack() as stack:
        source_fd = os.open(source, DIRECTORY_FLAGS)
        stack.callback(os.close, source_fd)
        # Probe and retain the existing advisory lock without creating or rewriting it.
        if entry_exists(LAUNCHER_LOCK, dir_fd=source_fd):
            lock = stack.enter_context(regular_reader(source_fd, LAUNCHER_LOCK))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError(f"Source {LAUNCHER_LOCK} is held; quit the old instance first") from error
        if entry_exists(CHROMIUM_LOCK, dir_fd=source_fd):
            raise ValueError(f"Source {CHROMIUM_LOCK} exists; verify the source app is stopped and resolve it manually")

        staging = Path(tempfile.mkdtemp(prefix=".chromium-profile-migrate-", dir=parent))
        try:
            copy_directory(source_fd, staging, top=True)
            publish(staging, destination)
        except BaseException:
            if entry_exists(staging):
                shutil.rmtree(staging)
            raise


def main():
    parser = argparse.ArgumentParser(
        description="Copy an offline Chromium-based app profile as the desktop user.",
        epilog=("Use desktop-owned source data, create a private destination parent, and prevent launches "
                "against both profiles throughout. "
                "The old launcher can forward same-backend launches despite the advisory lock. "
                "This is not a live database snapshot or host migration: it does not copy the host keyring, "
                "and saved credentials may not work."),
    )
    parser.add_argument("source", metavar="ABSOLUTE_SOURCE", type=Path, help="old app profile directory")
    parser.add_argument("destination", metavar="ABSOLUTE_DESTINATION", type=Path,
                        help="new, nonexistent app profile directory under the isolated home")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        migrate(args.source, args.destination)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    except KeyboardInterrupt:
        parser.exit(1, f"{parser.prog}: interrupted\n")


if __name__ == "__main__":
    main()
