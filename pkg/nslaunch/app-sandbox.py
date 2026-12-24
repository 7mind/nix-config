#!/usr/bin/env python3
import argparse
from contextlib import ExitStack, nullcontext
import fcntl
import os
import pwd
import secrets
import stat
import struct
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import re
import tempfile

from desktop_links import DIRECTORY_PREFIX, HOST_SOCKET, LINK_URI, POLICIES, SOCKET_NAME, callback_schemes, parse_routes
import desktop_portal_paths as portal
from nslaunch_status import running_app


GUEST_HOME = Path("/home/sandbox")
MOUNT_ROOT = PurePosixPath("/mnt")
CWD_MOUNT = MOUNT_ROOT / "cwd"
LINK_BIN_DIR = "/run/nslaunch/bin"
LINK_OPENER_PATH = f"{LINK_BIN_DIR}/xdg-open"
LINK_XDG_DIR = "/run/nslaunch/xdg"
LINK_HANDLER_SCHEMES = callback_schemes(tuple(POLICIES))
MACHINE_ID_FILE = "machine-id"
MACHINE_ID_PATTERN = re.compile(rb"^[0-9a-f]{32}\n$")
HOSTS_CONTENT = b"127.0.0.1 localhost\n::1 localhost\n"
GNOME_DCONF_PROFILE = "/etc/dconf/profile/nslaunch-gnome"
GNOME_DCONF_DATABASE = "/etc/dconf/db/nslaunch-gnome"
BUTTON_LAYOUT = re.compile(r"'[a-zA-Z0-9_, -]*(?::[a-zA-Z0-9_, -]*)?'")
V4L2_CAPABILITY = struct.Struct("=16s32s32s6I")
VIDIOC_QUERYCAP = (2 << 30) | (V4L2_CAPABILITY.size << 16) | (ord("V") << 8)
V4L2_CAPTURE = 0x00000001 | 0x00001000
V4L2_MEM2MEM = 0x00004000 | 0x00008000
V4L2_DEVICE_CAPS = 0x80000000


def wayland_mount(runtime: Path, stack: ExitStack, pass_fds: list[int]) -> list[str]:
    display = os.environ.get("WAYLAND_DISPLAY")
    if not display:
        return []
    source_runtime = Path(os.environ.get("XDG_RUNTIME_DIR", ""))
    if not source_runtime.is_absolute() or display in (".", "..") or "/" in display:
        raise ValueError("Wayland requires an absolute XDG_RUNTIME_DIR and a display socket basename")
    runtime_fd = private_directory(source_runtime, os.getuid(), stack)
    source_fd = os.open(display, os.O_PATH | os.O_NOFOLLOW, dir_fd=runtime_fd)
    stack.callback(os.close, source_fd)
    if not stat.S_ISSOCK(os.fstat(source_fd).st_mode):
        raise ValueError("Wayland display is not a Unix socket")
    pass_fds.append(source_fd)
    return ["--ro-bind-fd", str(source_fd), str(runtime / display), "--setenv", "WAYLAND_DISPLAY", display,
            "--setenv", "XDG_SESSION_TYPE", "wayland", "--setenv", "NIXOS_OZONE_WL", "1"]


def audio_mount(runtime: Path, uid: int, stack: ExitStack, pass_fds: list[int]) -> list[str]:
    pulse = runtime / "pulse" / "native"
    try:
        host_runtime = private_directory(Path(os.environ.get("XDG_RUNTIME_DIR", "")), uid, stack)
        pulse_dir = os.open("pulse", os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=host_runtime)
        stack.callback(os.close, pulse_dir)
        socket_fd = os.open("native", os.O_PATH | os.O_NOFOLLOW, dir_fd=pulse_dir)
        stack.callback(os.close, socket_fd)
        info = os.fstat(socket_fd)
        if info.st_uid != uid or not stat.S_ISSOCK(info.st_mode):
            raise ValueError("PulseAudio endpoint must be a socket owned by the desktop user")
    except FileNotFoundError:
        print("nslaunch: no session PulseAudio socket; audio is unavailable", file=sys.stderr)
        return []
    pass_fds.append(socket_fd)
    return ["--ro-bind-fd", str(socket_fd), str(pulse), "--setenv", "PULSE_SERVER", f"unix:{pulse}"]


def camera_mounts() -> list[str]:
    args = []
    for path in sorted(Path("/dev").glob("video*")):
        if not re.fullmatch(r"video[0-9]+", path.name):
            continue
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as device:
                info = os.fstat(device.fileno())
                if not stat.S_ISCHR(info.st_mode) or os.major(info.st_rdev) != 81:
                    continue
                raw = fcntl.ioctl(device.fileno(), VIDIOC_QUERYCAP, bytes(V4L2_CAPABILITY.size))
        except OSError:
            continue
        _, _, _, _, capabilities, device_caps, *_ = V4L2_CAPABILITY.unpack(raw)
        caps = device_caps if capabilities & V4L2_DEVICE_CAPS else capabilities
        if caps & V4L2_CAPTURE and not caps & V4L2_MEM2MEM:
            args += ["--dev-bind-try", str(path), str(path)]
    if not args:
        print("nslaunch: no accessible V4L2 capture device; camera is unavailable", file=sys.stderr)
    return args


def downloads_mount(source: Path, home_fd: int, uid: int, stack: ExitStack, pass_fds: list[int],
                    *, optional: bool = False) -> list[str]:
    if not source.is_absolute():
        raise ValueError("shared Downloads path must be absolute")
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        source_fd = os.open(source, flags)
    except FileNotFoundError:
        if optional:
            print("nslaunch: host Downloads directory is absent; Downloads is not shared", file=sys.stderr)
            return []
        raise
    stack.callback(os.close, source_fd)
    info = os.fstat(source_fd)
    if info.st_uid != uid or info.st_mode & 0o022:
        raise ValueError("shared Downloads must be owned by the desktop user and not writable by others")
    try:
        os.mkdir("Downloads", mode=0o700, dir_fd=home_fd)
    except FileExistsError:
        pass
    target_fd = os.open("Downloads", flags, dir_fd=home_fd)
    os.close(target_fd)
    pass_fds.append(source_fd)
    return ["--bind-fd", str(source_fd), str(GUEST_HOME / "Downloads")]


@dataclass(frozen=True)
class MountGrant:
    source: Path
    target: str
    read_only: bool


def shared_mounts(grants: list[MountGrant], mount_cwd: bool, stack: ExitStack, pass_fds: list[int]) -> list[str]:
    targets = {CWD_MOUNT} if mount_cwd else set()
    args = []
    for grant in grants:
        target = PurePosixPath(grant.target)
        if (str(target) != grant.target or ".." in target.parts or target == MOUNT_ROOT
                or not target.is_relative_to(MOUNT_ROOT)):
            raise ValueError(f"Mount target must be an absolute, normalized path below /mnt: {grant.target!r}")
        if any(target.is_relative_to(other) or other.is_relative_to(target) for other in targets):
            raise ValueError(f"Overlapping mount target: {target}")
        targets.add(target)
        if not grant.source.is_absolute():
            raise ValueError(f"Mount source must be absolute: {grant.source}")
        fd = os.open(grant.source, os.O_PATH | os.O_NOFOLLOW)
        stack.callback(os.close, fd)
        mode = os.fstat(fd).st_mode
        if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            raise ValueError(f"Mount source must be a regular file or directory, not a symlink: {grant.source}")
        pass_fds.append(fd)
        args.extend(["--ro-bind-fd" if grant.read_only else "--bind-fd", str(fd), str(target)])
    if mount_cwd:
        fd = os.open(".", os.O_PATH | os.O_DIRECTORY)
        stack.callback(os.close, fd)
        pass_fds.append(fd)
        args.extend(["--bind-fd", str(fd), str(CWD_MOUNT)])
    return args


def link_mount(opener: Path, runtime: Path, uid: int, schemes: tuple[str, ...], expose_legacy_socket: bool,
               stack: ExitStack, pass_fds: list[int]) -> list[str]:
    if not opener.is_absolute():
        raise ValueError("invalid sign-in link opener path")
    # Keep the shim below /run so nested buildFHSEnv apps see it too.
    args = ["--symlink", str(opener), LINK_OPENER_PATH]
    if expose_legacy_socket:
        host_runtime = Path(os.environ.get("XDG_RUNTIME_DIR", ""))
        address = Path(os.environ.get(HOST_SOCKET, ""))
        if (not host_runtime.is_absolute() or address.name != SOCKET_NAME
                or address.parent.parent != host_runtime or not address.parent.name.startswith(DIRECTORY_PREFIX)):
            raise ValueError("invalid sign-in link broker path")
        directory = private_directory(address.parent, uid, stack)
        source_fd = os.open(address.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=directory)
        stack.callback(os.close, source_fd)
        info = os.fstat(source_fd)
        if info.st_uid != uid or not stat.S_ISSOCK(info.st_mode) or info.st_mode & 0o077:
            raise ValueError("invalid sign-in link broker socket")
        pass_fds.append(source_fd)
        args += ["--ro-bind-fd", str(source_fd), str(runtime / SOCKET_NAME)]
    if not schemes:
        return args
    mime_types = [f"x-scheme-handler/{scheme}" for scheme in schemes]
    desktop_entry = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Sandbox Link Handler\n"
        f"Exec={LINK_OPENER_PATH} %u\n"
        "NoDisplay=true\n"
        f"MimeType={';'.join(mime_types)};\n"
    ).encode()
    mimeapps = ("[Default Applications]\n" + "".join(
        f"{mime}=nslaunch-link-opener.desktop\n" for mime in mime_types
    )).encode()
    mimeinfo = ("[MIME Cache]\n" + "".join(
        f"{mime}=nslaunch-link-opener.desktop;\n" for mime in mime_types
    )).encode()
    desktop_fd = data_file("nslaunch-link-desktop", desktop_entry)
    stack.callback(os.close, desktop_fd)
    mimeapps_fd = data_file("nslaunch-link-mimeapps", mimeapps)
    stack.callback(os.close, mimeapps_fd)
    mimeinfo_fd = data_file("nslaunch-link-mimeinfo", mimeinfo)
    stack.callback(os.close, mimeinfo_fd)
    pass_fds.extend((desktop_fd, mimeapps_fd, mimeinfo_fd))
    return [*args, "--ro-bind-data", str(desktop_fd), f"{LINK_XDG_DIR}/applications/nslaunch-link-opener.desktop",
            "--ro-bind-data", str(mimeapps_fd), f"{LINK_XDG_DIR}/applications/mimeapps.list",
            "--ro-bind-data", str(mimeinfo_fd), f"{LINK_XDG_DIR}/applications/mimeinfo.cache",
            "--setenv", "XDG_DATA_DIRS", LINK_XDG_DIR]


def file_identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino


def portal_mount(runtime: Path, uid: int, files: bool, shared_fds: list[int],
                 stack: ExitStack, pass_fds: list[int]) -> list[str]:
    host_runtime = Path(os.environ.get("XDG_RUNTIME_DIR", ""))
    source = Path(os.environ.get(portal.HOST_PORTAL_SOCKET, ""))
    if (not host_runtime.is_absolute() or source.parent.parent != host_runtime
            or not source.parent.name.startswith(portal.DIRECTORY_PREFIX) or source.name != portal.SOCKET):
        raise ValueError("invalid private portal socket path")
    protected = [path.resolve() for path in (source.parent, host_runtime / "bus", host_runtime / "doc")]
    protected_objects = {file_identity(path) for path in protected} - {None}
    covering_objects = {file_identity(p) for path in protected for p in (path, *path.parents)} - {None}
    for fd in shared_fds:
        # Check the object bwrap will actually mount, not a second lookup of its supplied path.
        info = os.fstat(fd)
        identity = (info.st_dev, info.st_ino)
        resolved = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if (not resolved.is_absolute() or file_identity(resolved) != identity
                or any(resolved.is_relative_to(path) or path.is_relative_to(resolved) for path in protected)
                or identity in covering_objects
                or any(file_identity(parent) in protected_objects for parent in resolved.parents)):
            raise ValueError("a shared path overlaps private portal or desktop bus state")
    parent = private_directory(source.parent, uid, stack)
    socket_fd = os.open(source.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
    stack.callback(os.close, socket_fd)
    info = os.fstat(socket_fd)
    if info.st_uid != uid or not stat.S_ISSOCK(info.st_mode) or info.st_mode & 0o077:
        raise ValueError("invalid private portal socket")
    pass_fds.append(socket_fd)
    guest_socket = runtime / portal.SOCKET
    args = ["--ro-bind-fd", str(socket_fd), str(guest_socket),
            "--setenv", "DBUS_SESSION_BUS_ADDRESS", f"unix:path={guest_socket}"]
    if files:
        view = Path(os.environ.get(portal.HOST_DOCUMENT_VIEW, ""))
        if view.parent != host_runtime / "doc/by-app" or not re.fullmatch(
                re.escape(portal.APP_ID_PREFIX) + r"[0-9a-f]{32}", view.name):
            raise ValueError("invalid scoped document portal view")
        view_fd = os.open(view, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, view_fd)
        pass_fds.append(view_fd)
        args += ["--ro-bind-fd", str(view_fd), str(portal.guest_documents(uid))]
    return args


def data_file(name: str, data: bytes) -> int:
    fd = os.memfd_create(name)
    os.write(fd, data)
    os.lseek(fd, 0, os.SEEK_SET)
    return fd


def gnome_title_bar(layout: str, schemas: str, modules: str, *, dconf: Path,
                    stack: ExitStack, pass_fds: list[int]) -> list[str]:
    if len(layout) > 256 or not BUTTON_LAYOUT.fullmatch(layout):
        print("nslaunch: invalid GNOME title-bar layout; using app defaults", file=sys.stderr)
        return []
    with tempfile.TemporaryDirectory(prefix="nslaunch-dconf-") as temporary:
        workspace = Path(temporary)
        keys = workspace / "keys"
        keys.mkdir()
        (keys / "layout").write_text(f"[org/gnome/desktop/wm/preferences]\nbutton-layout={layout}\n")
        database = workspace / "settings"
        subprocess.run([dconf, "compile", database, keys], check=True, timeout=5)
        database_fd = data_file("sandbox-gnome-dconf-db", database.read_bytes())
    stack.callback(os.close, database_fd)
    profile_fd = data_file("sandbox-gnome-dconf-profile", b"user-db:user\nsystem-db:nslaunch-gnome\n")
    stack.callback(os.close, profile_fd)
    pass_fds.extend((database_fd, profile_fd))
    return ["--setenv", "DCONF_PROFILE", GNOME_DCONF_PROFILE,
            "--setenv", "GSETTINGS_SCHEMA_DIR", schemas, "--setenv", "GIO_EXTRA_MODULES", modules,
            "--ro-bind-data", str(profile_fd), GNOME_DCONF_PROFILE,
            "--ro-bind-data", str(database_fd), GNOME_DCONF_DATABASE]


def private_directory(path: Path, uid: int, stack: ExitStack, *, dir_fd: int | None = None) -> int:
    if dir_fd is None and not path.is_absolute():
        raise ValueError("sandbox storage paths must be absolute")
    try:
        fd = os.open(path, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except NotADirectoryError as error:
        raise ValueError(f"{path} must be a private directory owned by the desktop user") from error
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if info.st_uid != uid or info.st_mode & 0o077:
        raise ValueError(f"{path} must be a private directory owned by the desktop user")
    return fd


def lock_file(directory: int, name: str, uid: int, stack: ExitStack) -> int:
    fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077 or info.st_nlink != 1:
        raise ValueError(f"{name} must be a private regular file owned by the desktop user")
    return fd


def profile_machine_id(directory: int, uid: int) -> bytes:
    try:
        fd = os.open(MACHINE_ID_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        generated = f"{secrets.token_hex(16)}\n".encode("ascii")
        fd = os.open(MACHINE_ID_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            os.write(fd, generated)
            os.fsync(fd)
        finally:
            os.close(fd)
        return generated
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077 or info.st_nlink != 1:
            raise ValueError(f"{MACHINE_ID_FILE} must be a private regular file owned by the desktop user")
        raw = os.read(fd, 64)
    finally:
        os.close(fd)
    if not MACHINE_ID_PATTERN.fullmatch(raw):
        raise ValueError(f"{MACHINE_ID_FILE} must contain 32 lowercase hex characters followed by a newline")
    return raw


def lease(directory: int, namespace: int, temp_dir: int, uid: int, stack: ExitStack) -> tuple[int, bytes]:
    # The lock lives beside the home, so desktop sessions with different
    # runtime dirs cannot use the same persistent home in different VPNs.
    temp = os.fstat(temp_dir)
    identity = f"{namespace} {temp.st_dev}:{temp.st_ino}\n".encode()
    with ExitStack() as coordination:
        fcntl.flock(lock_file(directory, "launch.lock", uid, coordination), fcntl.LOCK_EX)
        machine_id = profile_machine_id(directory, uid)
        fd = lock_file(directory, "active.lock", uid, stack)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if os.pread(fd, len(identity) + 1, 0) != identity:
                raise ValueError("close apps using the other VPN or desktop runtime before switching")
        else:
            os.ftruncate(fd, 0)
            os.write(fd, identity)
        fcntl.flock(fd, fcntl.LOCK_SH)
        return fd, machine_id


def timezone_args() -> list[str]:
    zoneinfo = Path("/etc/zoneinfo")
    localtime = Path("/etc/localtime")
    args = ["--ro-bind-try", str(zoneinfo), str(zoneinfo), "--setenv", "TZDIR", str(zoneinfo)]
    localtime_args = ["--ro-bind-try", str(localtime), str(localtime)]
    if localtime.is_symlink():
        target = Path(os.path.normpath(localtime.parent / localtime.readlink()))
        if target.is_relative_to(zoneinfo) and target.is_file() and target.resolve() == localtime.resolve():
            # A bind dereferences localtime, losing the zone ID that ICU reads from the link.
            localtime_args = ["--symlink", str(target), str(localtime)]
    args += localtime_args
    if "TZ" in os.environ:
        args += ["--setenv", "TZ", os.environ["TZ"]]
    return args


def launch(bwrap: Path, home: Path, temporary: Path, expected_netns: int, namespace_config: Path,
           bin_path: Path, certificate_archive: Path | None, title_bar: list[str] | None, gnome_dark: bool,
           audio: bool, camera: bool, downloads: Path | None, downloads_optional: bool, link_opener: Path | None,
           mounts: list[MountGrant], mount_cwd: bool, app_tag: list[str] | None, start_hidden: bool,
           portal_routes: str | None, portal_files: bool, command: list[str]) -> int:
    uid, gid = os.getuid(), os.getgid()
    if uid == 0:
        raise ValueError("app sandbox must run as an unprivileged user")
    if os.stat("/proc/self/ns/net").st_ino != expected_netns:
        raise ValueError("app sandbox did not enter the requested network namespace")
    if not Path(command[0]).is_absolute() or not bin_path.is_absolute():
        raise ValueError("bin path and application executable must be absolute")
    user = pwd.getpwuid(uid).pw_name
    runtime = Path("/run/user") / str(uid)
    with ExitStack() as stack:
        profile_fd = private_directory(home.parent, uid, stack)
        home_fd = private_directory(Path(home.name), uid, stack, dir_fd=profile_fd)
        tmp_fd = private_directory(temporary, uid, stack)
        lease_fd, machine_id = lease(profile_fd, expected_netns, tmp_fd, uid, stack)
        passwd = data_file("sandbox-passwd", f"{user}:x:{uid}:{gid}::{GUEST_HOME}:/bin/sh\n".encode())
        stack.callback(os.close, passwd)
        group = data_file("sandbox-group", f"{user}:x:{gid}:\n".encode())
        stack.callback(os.close, group)
        machine_id_fd = data_file("sandbox-machine-id", machine_id)
        stack.callback(os.close, machine_id_fd)
        hosts_fd = data_file("sandbox-hosts", HOSTS_CONTENT)
        stack.callback(os.close, hosts_fd)
        pass_fds = [home_fd, tmp_fd, lease_fd, passwd, group, machine_id_fd, hosts_fd]
        desktop = wayland_mount(runtime, stack, pass_fds)
        args = [str(bwrap), "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--hostname", "nslaunch",
                "--new-session", "--die-with-parent", "--sync-fd", str(lease_fd), "--cap-drop", "ALL", "--clearenv",
                "--ro-bind", "/nix/store", "/nix/store", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/dev/shm",
                "--bind-fd", str(tmp_fd), "/tmp", "--bind-fd", str(home_fd), str(GUEST_HOME),
                "--ro-bind", str(namespace_config / "resolv.conf"), "/etc/resolv.conf",
                "--ro-bind", str(namespace_config / "nsswitch.conf"), "/etc/nsswitch.conf",
                "--ro-bind", "/etc/os-release", "/etc/os-release",
                *timezone_args(),
                "--ro-bind-try", "/etc/ssl/certs", "/etc/ssl/certs", "--ro-bind-try", "/etc/fonts", "/etc/fonts",
                "--ro-bind-data", str(passwd), "/etc/passwd", "--ro-bind-data", str(group), "/etc/group",
                "--ro-bind-data", str(hosts_fd), "/etc/hosts", "--ro-bind-data", str(machine_id_fd), "/etc/machine-id",
                "--dir", "/var/lib/dbus", "--symlink", "/etc/machine-id", "/var/lib/dbus/machine-id",
                "--symlink", str(bin_path / "sh"), "/bin/sh", "--symlink", str(bin_path / "env"), "/usr/bin/env",
                "--perms", "0700", "--dir", str(runtime), "--setenv", "XDG_RUNTIME_DIR", str(runtime),
                "--setenv", "HOME", str(GUEST_HOME), "--setenv", "USER", user, "--setenv", "LOGNAME", user,
                "--setenv", "PATH", str(bin_path), "--setenv", "XDG_CONFIG_HOME", str(GUEST_HOME / ".config"),
                "--setenv", "XDG_DATA_HOME", str(GUEST_HOME / ".local/share"), "--setenv", "XDG_STATE_HOME",
                str(GUEST_HOME / ".local/state"), "--setenv", "XDG_CACHE_HOME", str(GUEST_HOME / ".cache")]
        if certificate_archive is not None:
            archive_fd = os.open(certificate_archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            stack.callback(os.close, archive_fd)
            if not stat.S_ISREG(os.fstat(archive_fd).st_mode):
                raise ValueError("configured certificate archive must be a regular file")
            args += ["--ro-bind-fd", str(archive_fd), "/run/nslaunch/brave-ca-archive"]
            pass_fds.append(archive_fd)
        if title_bar is not None:
            args += gnome_title_bar(*title_bar, dconf=bin_path / "dconf", stack=stack, pass_fds=pass_fds)
        if gnome_dark:
            args += ["--setenv", "GTK_THEME", "Adwaita:dark"]
        if audio:
            desktop += audio_mount(runtime, uid, stack, pass_fds)
        if camera:
            desktop += camera_mounts()
        grant_start = len(pass_fds)
        if downloads is not None:
            desktop += downloads_mount(downloads, home_fd, uid, stack, pass_fds, optional=downloads_optional)
        shared_files = shared_mounts(mounts, mount_cwd, stack, pass_fds)
        if portal_routes is not None or portal_files:
            desktop += portal_mount(runtime, uid, portal_files, [home_fd, tmp_fd, *pass_fds[grant_start:]], stack, pass_fds)
        if link_opener is not None:
            schemes = (LINK_HANDLER_SCHEMES if portal_routes is None
                       else callback_schemes(tuple(route.policy for route in parse_routes(portal_routes))))
            desktop += link_mount(link_opener, runtime, uid, schemes, portal_routes is None, stack, pass_fds)
            desktop += ["--setenv", "PATH", f"{LINK_BIN_DIR}:{bin_path}"]
            if (uri := os.environ.get(LINK_URI)) is not None:
                # Avoid leaving an OAuth URL in the long-lived wrapper and bwrap command lines.
                uri_fd = data_file("nslaunch-link-options", b"\0".join(map(os.fsencode, ("--setenv", LINK_URI, uri, ""))))
                stack.callback(os.close, uri_fd)
                pass_fds.append(uri_fd)
                desktop += ["--args", str(uri_fd)]
                command = [sys.executable, str(Path(__file__).with_name("desktop_links.py")), "exec", "--", *command]
        if app_tag is not None:
            args += ["--setenv", "NSLAUNCH_PROFILE", app_tag[0],
                     "--setenv", "NSLAUNCH_BACKEND", app_tag[1],
                     "--setenv", "NSLAUNCH_APP_ID", app_tag[2]]
        work_dir = CWD_MOUNT if mount_cwd else GUEST_HOME
        child = subprocess.Popen([*args, *desktop, *shared_files, "--chdir", str(work_dir), "--", *command], pass_fds=pass_fds)
        try:
            record = nullcontext() if app_tag is None else running_app(
                temporary.parent.parent, child.pid, *app_tag, start_hidden=start_hidden
            )
            with record:
                status = child.wait()
        finally:
            if child.poll() is None:
                child.terminate()
                child.wait()
        return status if status >= 0 else 128 - status


def main() -> int:
    parser = argparse.ArgumentParser(description="Run one application in an already-selected network namespace")
    parser.add_argument("--bwrap", type=Path, required=True)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--tmp", type=Path, required=True)
    parser.add_argument("--netns-inode", type=int, required=True)
    parser.add_argument("--namespace-config", type=Path, required=True)
    parser.add_argument("--bin-path", type=Path, required=True)
    parser.add_argument("--certificate-archive", type=Path)
    parser.add_argument("--gnome-title-bar", nargs=3, metavar=("LAYOUT", "SCHEMAS", "GIO_MODULES"))
    parser.add_argument("--gnome-dark", action="store_true")
    parser.add_argument("--audio", action="store_true")
    parser.add_argument("--camera", action="store_true")
    parser.add_argument("--downloads", type=Path)
    parser.add_argument("--downloads-try", type=Path)
    parser.add_argument("--link-opener", type=Path)
    parser.add_argument("--portal-url-routes")
    parser.add_argument("--portal-files", action="store_true")
    parser.add_argument("--ro-mount", nargs=2, action="append", default=[], metavar=("SOURCE", "TARGET"))
    parser.add_argument("--rw-mount", nargs=2, action="append", default=[], metavar=("SOURCE", "TARGET"))
    parser.add_argument("--mount-cwd", action="store_true")
    parser.add_argument("--start-hidden", action="store_true")
    parser.add_argument("--app-tag", nargs=4, metavar=("PROFILE", "BACKEND", "APP_ID", "APP_NAME"))
    parser.add_argument("command", nargs="+")
    args = parser.parse_args()
    mounts = [MountGrant(Path(source), target, True) for source, target in args.ro_mount]
    mounts += [MountGrant(Path(source), target, False) for source, target in args.rw_mount]
    downloads = args.downloads if args.downloads is not None else args.downloads_try
    downloads_optional = args.downloads is None and args.downloads_try is not None
    try:
        return launch(args.bwrap, args.home, args.tmp, args.netns_inode, args.namespace_config,
                      args.bin_path, args.certificate_archive, args.gnome_title_bar, args.gnome_dark,
                      args.audio, args.camera, downloads, downloads_optional, args.link_opener, mounts,
                      args.mount_cwd, args.app_tag, args.start_hidden, args.portal_url_routes, args.portal_files,
                      args.command)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"nslaunch: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
