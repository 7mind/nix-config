#!/usr/bin/env python3
"""User-side state, catalog, XDG persistence, and desktop launcher management for nslaunch."""

import argparse
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import pwd
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time


COLOR_PATTERN = re.compile(r"^#[0-9a-fA-F]{6}$")
NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,23}$")
BACKEND_LABELS = {"ts": "Tailscale", "wg": "WireGuard", "nb": "NetBird", "ssh": "SSH Proxy"}
BROWSER_APPS = ("brave", "chromium", "firefox")
MOUNT_ROOT = PurePosixPath("/mnt")
DEFAULT_PALETTE = [
    "#3584E4",  # Blue
    "#26A269",  # Green
    "#E66100",  # Orange
    "#9141AC",  # Purple
    "#C01C28",  # Red
    "#2EC27E",  # Teal
    "#E5A50A",  # Yellow
    "#63452C",  # Brown
]


def _load_sibling(module_name: str, filename: str):
    path = Path(__file__).with_name(filename)
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load sibling module {filename}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def xdg_dir(env_name: str, fallback_rel: str) -> Path:
    raw = os.environ.get(env_name, "")
    if raw.startswith("/"):
        return Path(raw)
    home = os.environ.get("HOME", "")
    if not home.startswith("/"):
        home = pwd.getpwuid(os.getuid()).pw_dir
    return Path(home) / fallback_rel


def xdg_config_path() -> Path:
    return xdg_dir("XDG_CONFIG_HOME", ".config") / "nslaunch" / "sandboxes.json"


def xdg_data_root() -> Path:
    return xdg_dir("XDG_DATA_HOME", ".local/share") / "nslaunch"


def xdg_applications_dir() -> Path:
    return xdg_dir("XDG_DATA_HOME", ".local/share") / "applications"


def atomic_write_text(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as tmp:
            staging = Path(tmp.name)
            os.chmod(tmp.fileno(), mode)
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        staging.replace(path)
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


def load_manifest(manifest_path: Path) -> dict:
    return json.loads(manifest_path.read_text())


def current_username() -> str:
    return pwd.getpwuid(os.getuid()).pw_name


def load_xdg_state(path: Path | None = None) -> dict:
    target = path or xdg_config_path()
    try:
        data = json.loads(target.read_text())
    except FileNotFoundError:
        return {"version": 1, "sandboxes": {}}
    except (OSError, ValueError):
        return {"version": 1, "sandboxes": {}}
    if not isinstance(data, dict) or not isinstance(data.get("sandboxes"), dict):
        return {"version": 1, "sandboxes": {}}
    return {"version": 1, "sandboxes": dict(data["sandboxes"])}


def save_xdg_state(state: dict, path: Path | None = None) -> None:
    target = path or xdg_config_path()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write_text(target, json.dumps({"version": 1, "sandboxes": state.get("sandboxes", {})}, indent=2) + "\n", 0o600)


def validate_color(color: str | None) -> str | None:
    if color is None or color == "":
        return None
    if not isinstance(color, str) or not COLOR_PATTERN.fullmatch(color):
        raise ValueError("Tray color must be #RRGGBB")
    return color.upper()


def default_downloads_path() -> str:
    home = os.environ.get("HOME", "")
    if not home.startswith("/"):
        home = pwd.getpwuid(os.getuid()).pw_dir
    return str(Path(home) / "Downloads")


def normalize_share_downloads(raw) -> bool:
    if raw is None:
        return True
    if not isinstance(raw, bool):
        raise ValueError("shareDownloads must be a boolean")
    return raw


def _validate_mount_target(raw_target: str, seen: set[PurePosixPath]) -> PurePosixPath:
    if not isinstance(raw_target, str) or not raw_target or any(ord(ch) < 32 for ch in raw_target):
        raise ValueError(f"Mount target must be a valid path below /mnt: {raw_target!r}")
    target = PurePosixPath(raw_target)
    if (str(target) != raw_target or ".." in target.parts or target == MOUNT_ROOT
            or not target.is_relative_to(MOUNT_ROOT)):
        raise ValueError(f"Mount target must be an absolute, normalized path below /mnt: {raw_target!r}")
    if any(target.is_relative_to(other) or other.is_relative_to(target) for other in seen):
        raise ValueError(f"Overlapping mount target: {target}")
    return target


def normalize_mounts(raw_mounts: dict | None, reserved_targets: list[str] | tuple[str, ...] = ()) -> dict:
    seen: set[PurePosixPath] = set()
    for reserved in reserved_targets:
        if isinstance(reserved, str) and reserved.startswith("/mnt/"):
            seen.add(PurePosixPath(reserved))
    if raw_mounts is None:
        return {"readOnly": [], "readWrite": []}
    if not isinstance(raw_mounts, dict):
        raise ValueError("mounts configuration must be an object")
    unknown = set(raw_mounts) - {"readOnly", "readWrite"}
    if unknown:
        raise ValueError(f"Unknown mounts keys: {sorted(unknown)}")
    result: dict[str, list[dict[str, str]]] = {"readOnly": [], "readWrite": []}
    for key in ("readOnly", "readWrite"):
        entries = raw_mounts.get(key)
        if entries is None:
            continue
        if not isinstance(entries, list):
            raise ValueError(f"mounts.{key} must be a list")
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError(f"Invalid mount entry in mounts.{key}")
            source = entry.get("source")
            target_raw = entry.get("target")
            if not isinstance(source, str) or not source.startswith("/") or any(ord(ch) < 32 for ch in source):
                raise ValueError(f"Mount source must be an absolute path: {source!r}")
            target = _validate_mount_target(target_raw, seen)
            seen.add(target)
            result[key].append({"source": source, "target": str(target)})
    return result


def enabled_app_readonly_mounts(apps_cfg: dict, catalog: dict) -> list[dict[str, str]]:
    mounts: list[dict[str, str]] = []
    for app_id, app_state in apps_cfg.items():
        if not app_state.get("enabled"):
            continue
        spec = catalog.get(app_id)
        if not spec:
            continue
        for item in spec.get("readOnlyMounts") or []:
            if isinstance(item, dict) and isinstance(item.get("source"), str) and isinstance(item.get("target"), str):
                mounts.append({"source": item["source"], "target": item["target"], "app": spec.get("name", app_id)})
    return mounts


def normalize_permissions(raw: dict | None, defaults: dict) -> dict:
    perms = raw if isinstance(raw, dict) else {}
    return {
        "audio": bool(perms.get("audio", defaults.get("audio", False))),
        "camera": bool(perms.get("camera", defaults.get("camera", False))),
    }


def normalize_apps_config(raw_apps: dict | None, catalog: dict) -> dict:
    """Validate and normalize a dynamic sandbox's apps map against the host app catalog."""
    if raw_apps is None:
        brave_defaults = catalog.get("brave", {}).get("defaultPermissions", {})
        return {
            "brave": {
                "enabled": True,
                "permissions": normalize_permissions(None, brave_defaults),
                "autostart": False,
                "startHidden": False,
            }
        }
    if not isinstance(raw_apps, dict):
        raise ValueError("apps configuration must be an object")
    result = {}
    for app_id, entry in raw_apps.items():
        if app_id not in catalog:
            raise ValueError(f"Unknown catalog application: {app_id!r}")
        if not isinstance(entry, dict):
            raise ValueError(f"Invalid configuration for application {app_id!r}")
        defaults = catalog[app_id].get("defaultPermissions", {})
        autostart = bool(entry.get("autostart", False))
        start_hidden = bool(entry.get("startHidden", False))
        result[app_id] = {
            "enabled": bool(entry.get("enabled", True)),
            "permissions": normalize_permissions(entry.get("permissions"), defaults),
            "autostart": autostart,
            "startHidden": start_hidden,
        }
    return result


def query_dynamicd(manifest: dict, request: dict, *, long_timeout: bool = False) -> dict:
    dynamic_cfg = manifest.get("dynamic") or {}
    if not dynamic_cfg.get("enabled"):
        return {"error": "Dynamic sandboxes are not enabled on this host"}
    socket_path = dynamic_cfg.get("socketPath")
    if not socket_path:
        return {"error": "Dynamic sandbox socket is not configured"}
    dyn_mod = _load_sibling("nslaunch_dynamicd", "dynamicd.py")
    timeout = dyn_mod.SEARCH_REPLY_TIMEOUT if long_timeout else dyn_mod.DEFAULT_REPLY_TIMEOUT
    try:
        return dyn_mod.exchange(socket_path, request, timeout=timeout)
    except (OSError, ValueError, dyn_mod.DynamicError) as error:
        return {"error": str(error) if isinstance(error, dyn_mod.DynamicError) else "Dynamic sandbox service is unavailable"}


def list_live_dynamic(manifest: dict) -> list[dict]:
    dynamic_cfg = manifest.get("dynamic") or {}
    user = current_username()
    if not dynamic_cfg.get("enabled") or user not in dynamic_cfg.get("users", []):
        return []
    reply = query_dynamicd(manifest, {"operation": "list"})
    if "error" in reply:
        return []
    sandboxes = reply.get("sandboxes")
    return sandboxes if isinstance(sandboxes, list) else []


def desktop_file_name(backend: str, profile: str, app_id: str) -> str:
    return f"nslaunch-dyn-{backend}-{profile}-{app_id}.desktop"


def sync_desktop_files(manifest: dict, live_dynamic: list[dict], xdg_state: dict,
                       apps_dir: Path | None = None) -> None:
    target_dir = apps_dir or xdg_applications_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    catalog = manifest.get("appCatalog") or {}
    launch_bin = manifest.get("launchBin") or "nslaunch"
    expected: set[str] = set()

    for record in live_dynamic:
        name = record["name"]
        backend = record["backend"]
        backend_label = "NordVPN" if record.get("nordvpn") else BACKEND_LABELS.get(backend, backend.upper())
        entry = (xdg_state.get("sandboxes") or {}).get(name) or {}
        apps_cfg = entry.get("apps")
        try:
            normalized = normalize_apps_config(apps_cfg, catalog)
        except ValueError:
            normalized = normalize_apps_config(None, catalog)

        for app_id, app_state in normalized.items():
            if not app_state.get("enabled"):
                continue
            spec = catalog.get(app_id)
            if not spec:
                continue
            filename = desktop_file_name(backend, name, app_id)
            expected.add(filename)
            lines = [
                "[Desktop Entry]",
                "Type=Application",
                f"Name={spec['name']} — {name} ({backend_label})",
                f"Exec={launch_bin} {backend} {name} {app_id} %U",
                f"Icon={spec['icon']}",
                "Terminal=false",
            ]
            if app_id in BROWSER_APPS:
                wm_class = f"{app_id}-{backend}-{name}"
                lines.append("GenericName=Isolated web browser")
                lines.append("Categories=Network;WebBrowser;")
                lines.append(f"StartupWMClass={wm_class}")
            if spec.get("mimeTypes"):
                lines.append("MimeType=" + ";".join(spec["mimeTypes"]) + ";")
            lines.append("X-Nslaunch-Source=dynamic")
            lines.append(f"X-Nslaunch-Sandbox={name}")
            atomic_write_text(target_dir / filename, "\n".join(lines) + "\n", 0o644)

    for existing in target_dir.glob("nslaunch-dyn-*.desktop"):
        if existing.name not in expected:
            existing.unlink(missing_ok=True)


def build_desktop_profiles(manifest: dict, live_dynamic: list[dict] | None = None,
                           xdg_state: dict | None = None) -> list[dict]:
    user = current_username()
    catalog = manifest.get("appCatalog") or {}
    profiles = []

    for prof in manifest.get("declarativeProfiles") or []:
        if prof.get("user") != user:
            continue
        item = dict(prof)
        item["source"] = "declarative"
        profiles.append(item)

    dyn_list = live_dynamic if live_dynamic is not None else list_live_dynamic(manifest)
    state = xdg_state if xdg_state is not None else load_xdg_state()
    saved = state.get("sandboxes") or {}

    for record in dyn_list:
        name = record["name"]
        backend = record["backend"]
        meta = saved.get(name) or {}
        try:
            tray_color = validate_color(meta.get("trayColor"))
        except ValueError:
            tray_color = None
        try:
            apps_cfg = normalize_apps_config(meta.get("apps"), catalog)
        except ValueError:
            apps_cfg = normalize_apps_config(None, catalog)
        try:
            share_downloads = normalize_share_downloads(meta.get("shareDownloads"))
        except ValueError:
            share_downloads = True
        app_ro_mounts = enabled_app_readonly_mounts(apps_cfg, catalog)
        try:
            mounts = normalize_mounts(meta.get("mounts"), [m["target"] for m in app_ro_mounts])
        except ValueError:
            mounts = {"readOnly": [], "readWrite": []}

        apps_list = []
        for app_id, app_state in apps_cfg.items():
            if not app_state.get("enabled"):
                continue
            spec = catalog.get(app_id)
            if not spec:
                continue
            apps_list.append({
                "profile": name,
                "backend": backend,
                "appId": app_id,
                "app": spec["name"],
                "icon": spec["icon"],
                "permissions": app_state["permissions"],
                "autostart": bool(app_state.get("autostart", False)),
                "startHidden": bool(app_state.get("startHidden", False)),
                "namespace": record["namespace"],
                "trayColor": tray_color,
            })
        profiles.append({
            "name": name,
            "user": user,
            "source": "dynamic",
            "namespace": record["namespace"],
            "slot": record["slot"],
            "trayColor": tray_color,
            "tailscale": backend == "ts",
            "netbird": False,
            "wireguard": backend == "wg",
            "nordvpn": bool(record.get("nordvpn", False)),
            "ssh": backend == "ssh",
            "sshHost": meta.get("sshHost", "") if backend == "ssh" else None,
            "sshDns": meta.get("sshDns", (manifest.get("dynamic") or {}).get("sshDefaultDns", "1.1.1.1")) if backend == "ssh" else None,
            "shareDownloads": share_downloads,
            "downloadsPath": default_downloads_path(),
            "mounts": mounts,
            "appReadOnlyMounts": app_ro_mounts,
            "apps": apps_list,
            "appConfig": apps_cfg,
            "createdAt": record.get("createdAt", ""),
        })
    return profiles


def build_restore_targets(manifest: dict, live_dynamic: list[dict] | None = None,
                          xdg_state: dict | None = None) -> dict[str, dict[str, dict]]:
    targets = {
        profile: {app_id: dict(app) for app_id, app in apps.items()}
        for profile, apps in (manifest.get("restoreApps") or {}).items()
    }
    catalog = manifest.get("appCatalog") or {}
    dyn_list = live_dynamic if live_dynamic is not None else list_live_dynamic(manifest)
    state = xdg_state if xdg_state is not None else load_xdg_state()
    saved = state.get("sandboxes") or {}

    for record in dyn_list:
        name = record["name"]
        meta = saved.get(name) or {}
        try:
            tray_color = validate_color(meta.get("trayColor"))
        except ValueError:
            tray_color = None
        try:
            apps_cfg = normalize_apps_config(meta.get("apps"), catalog)
        except ValueError:
            apps_cfg = normalize_apps_config(None, catalog)
        profile_targets = {}
        for app_id, spec in catalog.items():
            if app_id in apps_cfg and not apps_cfg[app_id].get("enabled"):
                continue
            if app_id not in apps_cfg:
                continue
            profile_targets[app_id] = {
                "app": spec["name"],
                "icon": spec["icon"],
                "trayColor": tray_color,
                "panelIcon": bool(spec.get("panelIcon", True)),
                "showWhileVisible": bool(spec.get("showWhileVisible", True)),
                "reopenHidden": bool(spec.get("reopenHidden", False)),
                "source": "dynamic",
                "permissions": apps_cfg[app_id]["permissions"],
            }
        targets[name] = profile_targets
    return targets


def catalog_summary(manifest: dict) -> dict:
    user = current_username()
    dyn = manifest.get("dynamic") or {}
    allowed = bool(dyn.get("enabled")) and user in dyn.get("users", [])
    backends = []
    if allowed:
        if dyn.get("tsEnabled"):
            backends.append({"id": "ts", "label": "Tailscale", "description": "Independent Tailscale node in its own network namespace"})
        if dyn.get("wgEnabled"):
            label = "NordVPN (WireGuard)" if dyn.get("nordvpn") else "WireGuard"
            backends.append({"id": "wg", "label": label, "description": "Independent WireGuard tunnel with dedicated exit selection"})
        if dyn.get("sshEnabled"):
            backends.append({"id": "ssh", "label": "SSH Proxy", "description": "Independent tunnel over an existing SSH host (TCP + DNS, no remote software)"})
    apps = []
    for app_id, spec in (manifest.get("appCatalog") or {}).items():
        apps.append({
            "id": app_id,
            "name": spec["name"],
            "icon": spec["icon"],
            "defaultPermissions": normalize_permissions(spec.get("defaultPermissions"), {"audio": False, "camera": False}),
            "readOnlyMounts": spec.get("readOnlyMounts") or [],
            "defaultEnabled": app_id == "brave",
        })
    return {
        "dynamicEnabled": allowed and bool(backends),
        "backends": backends,
        "palette": DEFAULT_PALETTE,
        "sshDefaultDns": dyn.get("sshDefaultDns", "1.1.1.1"),
        "downloadsPath": default_downloads_path(),
        "apps": apps,
    }


def resolve_dynamic_launch(manifest: dict, backend: str, profile: str, command: str) -> dict | None:
    live = list_live_dynamic(manifest)
    match = next((item for item in live if item["name"] == profile and item["backend"] == backend), None)
    if match is None:
        return None
    catalog = manifest.get("appCatalog") or {}
    state = load_xdg_state()
    meta = (state.get("sandboxes") or {}).get(profile) or {}
    try:
        apps_cfg = normalize_apps_config(meta.get("apps"), catalog)
    except ValueError:
        apps_cfg = normalize_apps_config(None, catalog)

    app_entry = apps_cfg.get(command)
    spec = catalog.get(command) if (app_entry and app_entry.get("enabled")) else None
    if spec is None:
        return {
            "mode": "network-only",
            "namespace": match["namespace"],
            "backend": backend,
            "profile": profile,
        }
    enabled_browsers = [
        browser_id
        for browser_id in BROWSER_APPS
        if apps_cfg.get(browser_id, {}).get("enabled") and browser_id in catalog
    ]
    sign_in_apps = [
        (aid, catalog[aid].get("browserSignIn"))
        for aid, state in apps_cfg.items()
        if state.get("enabled") and aid in catalog and catalog[aid].get("browserSignIn") in ("slack", "zoom")
    ]
    app_sign_in = spec.get("browserSignIn")
    link_routes = "none"
    if app_sign_in in ("slack", "zoom") and enabled_browsers:
        link_routes = ",".join(f"{app_sign_in}-web:{browser_id}" for browser_id in enabled_browsers)
    elif command in enabled_browsers and sign_in_apps:
        link_routes = ",".join(f"{kind}-callback:{aid}" for aid, kind in sign_in_apps)
    try:
        share_downloads = normalize_share_downloads(meta.get("shareDownloads"))
    except ValueError:
        share_downloads = True
    app_ro_mounts = spec.get("readOnlyMounts") or []
    try:
        sandbox_mounts = normalize_mounts(meta.get("mounts"), [m["target"] for m in app_ro_mounts])
    except ValueError:
        sandbox_mounts = {"readOnly": [], "readWrite": []}
    return {
        "mode": "app",
        "namespace": match["namespace"],
        "backend": backend,
        "profile": profile,
        "appId": command,
        "appName": spec["name"],
        "executable": spec["executable"],
        "isBrave": command == "brave",
        "desktopClass": f"brave-{backend}-{profile}",
        "gnomeAppearance": bool(spec.get("gnomeAppearance", False)),
        "linkRoutes": link_routes,
        "permissions": app_entry["permissions"],
        "shareDownloads": share_downloads,
        "downloadsPath": default_downloads_path(),
        "readOnlyMounts": [*sandbox_mounts["readOnly"], *app_ro_mounts],
        "readWriteMounts": sandbox_mounts["readWrite"],
        "startHiddenArgs": list(spec.get("startHiddenArgs") or []),
    }


def stop_running_apps(runtime: Path, profile: str, backend: str | None = None, app_id: str | None = None) -> int:
    status_mod = _load_sibling("nslaunch_status", "nslaunch_status.py")
    stopped = 0
    for active in status_mod.active_apps(runtime):
        if active.profile != profile:
            continue
        if backend is not None and active.backend != backend:
            continue
        if app_id is not None and active.app_id != app_id:
            continue
        try:
            os.kill(active.pid, signal.SIGTERM)
            stopped += 1
        except ProcessLookupError:
            pass
        except PermissionError:
            pass
    return stopped


def _systemctl_user(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["systemctl", "--user", *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=check,
    )


def _import_ssh_agent_env() -> None:
    if os.environ.get("SSH_AUTH_SOCK"):
        _systemctl_user("import-environment", "SSH_AUTH_SOCK", check=False)


def _ssh_unit(name: str) -> str:
    return f"nslaunch-ssh@{name}.service"


def _ssh_status_dict(manifest: dict, name: str) -> dict:
    ssh_mod = _load_sibling("nslaunch_ssh_tunnel", "ssh_tunnel.py")
    state = load_xdg_state()
    meta = (state.get("sandboxes") or {}).get(name) or {}
    default_dns = (manifest.get("dynamic") or {}).get("sshDefaultDns", "1.1.1.1")
    host = meta.get("sshHost", "")
    dns = meta.get("sshDns", default_dns)
    active_proc = _systemctl_user("is-active", _ssh_unit(name), check=False)
    service_active = active_proc.returncode == 0
    file_data = {}
    try:
        st_file = ssh_mod.status_file_path(name)
        if st_file.exists():
            raw = json.loads(st_file.read_text())
            if isinstance(raw, dict):
                file_data = raw
    except (OSError, ValueError):
        file_data = {}

    if not service_active:
        return {
            "state": "Disconnected",
            "host": host,
            "dns": dns,
            "connectedSince": None,
            "lastError": file_data.get("lastError"),
            "reconnectCount": int(file_data.get("reconnectCount") or 0),
            "serviceActive": False,
        }
    return {
        "state": file_data.get("state") or "Connecting",
        "host": file_data.get("host") or host,
        "dns": file_data.get("dns") or dns,
        "connectedSince": file_data.get("connectedSince"),
        "lastError": file_data.get("lastError"),
        "reconnectCount": int(file_data.get("reconnectCount") or 0),
        "serviceActive": True,
    }


def _wait_ssh_status(manifest: dict, name: str, timeout_s: float = 1.5) -> dict:
    deadline = time.monotonic() + timeout_s
    st = _ssh_status_dict(manifest, name)
    while time.monotonic() < deadline and st.get("state") == "Connecting":
        time.sleep(0.15)
        st = _ssh_status_dict(manifest, name)
    return st


def dynamic_create(manifest: dict, name: str, backend: str, color: str | None, apps_raw: dict | None,
                   *, ssh_host: str | None = None, ssh_dns: str | None = None,
                   share_downloads: bool | None = None, mounts_raw: dict | None = None) -> dict:
    if not NAME_PATTERN.fullmatch(name):
        raise ValueError("Sandbox name must be 1–24 lowercase letters, digits, or hyphens")
    catalog = manifest.get("appCatalog") or {}
    clean_color = validate_color(color)
    apps_cfg = normalize_apps_config(apps_raw, catalog)
    clean_share_dl = normalize_share_downloads(share_downloads)
    reserved = [m["target"] for m in enabled_app_readonly_mounts(apps_cfg, catalog)]
    clean_mounts = normalize_mounts(mounts_raw, reserved)

    ssh_extra: dict = {}
    if backend == "ssh":
        ssh_mod = _load_sibling("nslaunch_ssh_tunnel", "ssh_tunnel.py")
        default_dns = (manifest.get("dynamic") or {}).get("sshDefaultDns", "1.1.1.1")
        ssh_extra["sshHost"] = ssh_mod.validate_ssh_host(ssh_host or "")
        ssh_extra["sshDns"] = ssh_mod.validate_dns_ip(ssh_dns, default=default_dns)

    reply = query_dynamicd(manifest, {"operation": "create", "name": name, "backend": backend})
    if "error" in reply:
        raise ValueError(reply["error"])

    state = load_xdg_state()
    state["sandboxes"][name] = {
        "backend": backend,
        "trayColor": clean_color,
        "apps": apps_cfg,
        "shareDownloads": clean_share_dl,
        "mounts": clean_mounts,
        **ssh_extra,
    }
    save_xdg_state(state)
    live = list_live_dynamic(manifest)
    sync_desktop_files(manifest, live, state)
    if backend == "ssh":
        _import_ssh_agent_env()
        _systemctl_user("enable", "--now", _ssh_unit(name), check=False)
    created = next((p for p in build_desktop_profiles(manifest, live, state) if p["name"] == name), None)
    return {"sandbox": created or reply["sandbox"]}


def dynamic_update(manifest: dict, name: str, color_provided: bool, color: str | None,
                   apps_provided: bool, apps_raw: dict | None,
                   *, ssh_host: str | None = None, ssh_dns: str | None = None,
                   share_downloads: bool | None = None,
                   mounts_provided: bool = False, mounts_raw: dict | None = None) -> dict:
    live = list_live_dynamic(manifest)
    match = next((item for item in live if item["name"] == name), None)
    if match is None:
        raise ValueError(f"Dynamic sandbox '{name}' not found")
    catalog = manifest.get("appCatalog") or {}
    state = load_xdg_state()
    entry = dict((state.get("sandboxes") or {}).get(name) or {"backend": match["backend"]})
    entry["backend"] = match["backend"]
    if color_provided:
        entry["trayColor"] = validate_color(color)
    if apps_provided:
        entry["apps"] = normalize_apps_config(apps_raw, catalog)
    elif "apps" not in entry:
        entry["apps"] = normalize_apps_config(None, catalog)
    if share_downloads is not None:
        entry["shareDownloads"] = normalize_share_downloads(share_downloads)
    elif "shareDownloads" not in entry:
        entry["shareDownloads"] = True
    reserved = [m["target"] for m in enabled_app_readonly_mounts(entry["apps"], catalog)]
    if mounts_provided:
        entry["mounts"] = normalize_mounts(mounts_raw, reserved)
    elif "mounts" in entry:
        entry["mounts"] = normalize_mounts(entry["mounts"], reserved)
    else:
        entry["mounts"] = {"readOnly": [], "readWrite": []}
    ssh_changed = False
    if match["backend"] == "ssh":
        ssh_mod = _load_sibling("nslaunch_ssh_tunnel", "ssh_tunnel.py")
        default_dns = (manifest.get("dynamic") or {}).get("sshDefaultDns", "1.1.1.1")
        if ssh_host is not None:
            entry["sshHost"] = ssh_mod.validate_ssh_host(ssh_host)
            ssh_changed = True
        if ssh_dns is not None:
            entry["sshDns"] = ssh_mod.validate_dns_ip(ssh_dns, default=default_dns)
            ssh_changed = True
    state["sandboxes"][name] = entry
    save_xdg_state(state)
    sync_desktop_files(manifest, live, state)
    if ssh_changed:
        _import_ssh_agent_env()
        _systemctl_user("reload-or-restart", _ssh_unit(name), check=False)
    updated = next((p for p in build_desktop_profiles(manifest, live, state) if p["name"] == name), None)
    return {"sandbox": updated}


def dynamic_destroy(manifest: dict, name: str, delete_data: bool) -> dict:
    runtime_env = os.environ.get("XDG_RUNTIME_DIR", "")
    if runtime_env.startswith("/"):
        stop_running_apps(Path(runtime_env) / "nslaunch", name)
    live_before = list_live_dynamic(manifest)
    match = next((item for item in live_before if item["name"] == name), None)
    if match is not None and match.get("backend") == "ssh":
        _systemctl_user("disable", "--now", _ssh_unit(name), check=False)
        if runtime_env.startswith("/"):
            (Path(runtime_env) / "nslaunch" / f"ssh-{name}.status.json").unlink(missing_ok=True)
    reply = query_dynamicd(manifest, {"operation": "destroy", "name": name})
    if "error" in reply:
        raise ValueError(reply["error"])

    state = load_xdg_state()
    state["sandboxes"].pop(name, None)
    save_xdg_state(state)
    live = list_live_dynamic(manifest)
    sync_desktop_files(manifest, live, state)

    deleted_data = False
    if delete_data and NAME_PATTERN.fullmatch(name):
        profile_root = xdg_data_root() / "profiles" / name
        if profile_root.exists() and not profile_root.is_symlink():
            shutil.rmtree(profile_root)
            deleted_data = True
        net_only = xdg_data_root() / "network-only"
        for backend in ("ts", "wg", "ssh"):
            net_dir = net_only / backend / name
            if net_dir.exists() and not net_dir.is_symlink():
                shutil.rmtree(net_dir)
    return {"destroyed": name, "deletedData": deleted_data}


def ssh_desktop_control(manifest: dict, profile: str, args: list[str]) -> tuple[dict, int]:
    if not args:
        return {"error": "Missing SSH operation"}, 2
    op = args[0]
    ssh_mod = _load_sibling("nslaunch_ssh_tunnel", "ssh_tunnel.py")
    dyn = manifest.get("dynamic") or {}
    ssh_bin = dyn.get("sshBin", "ssh")
    keyscan_bin = dyn.get("sshKeyscanBin", "ssh-keyscan")
    keygen_bin = dyn.get("sshKeygenBin", "ssh-keygen")

    if op == "hosts":
        return {"hosts": ssh_mod.parse_ssh_config()}, 0

    live = list_live_dynamic(manifest)
    if not any(item["name"] == profile and item["backend"] == "ssh" for item in live):
        return {"error": f"Dynamic SSH sandbox '{profile}' not found"}, 1

    if op == "status":
        return {"status": _ssh_status_dict(manifest, profile)}, 0
    if op == "connect":
        _import_ssh_agent_env()
        res = _systemctl_user("start", _ssh_unit(profile), check=False)
        if res.returncode != 0:
            return {"error": (res.stderr or "Could not start SSH tunnel user service").strip()}, 1
        return {"status": _wait_ssh_status(manifest, profile)}, 0
    if op == "disconnect":
        res = _systemctl_user("stop", _ssh_unit(profile), check=False)
        if res.returncode != 0:
            return {"error": (res.stderr or "Could not stop SSH tunnel user service").strip()}, 1
        return {"status": _ssh_status_dict(manifest, profile)}, 0
    if op == "reconnect":
        _import_ssh_agent_env()
        res = _systemctl_user("reload-or-restart", _ssh_unit(profile), check=False)
        if res.returncode != 0:
            return {"error": (res.stderr or "Could not restart SSH tunnel user service").strip()}, 1
        return {"status": _wait_ssh_status(manifest, profile)}, 0
    if op == "set-host":
        if len(args) not in (2, 3):
            return {"error": "set-host requires HOST [DNS]"}, 2
        host = args[1]
        dns = args[2] if len(args) == 3 else None
        dynamic_update(manifest, profile, False, None, False, None, ssh_host=host, ssh_dns=dns)
        return {"status": _wait_ssh_status(manifest, profile)}, 0
    if op in ("inspect-host-key", "trust-host-key"):
        target_host = args[1] if len(args) >= 2 else ((load_xdg_state().get("sandboxes") or {}).get(profile) or {}).get("sshHost", "")
        if not target_host:
            return {"error": "No SSH host configured for this sandbox"}, 2
        if op == "inspect-host-key":
            return ssh_mod.inspect_host_key(ssh_bin, keyscan_bin, keygen_bin, target_host), 0
        trusted = ssh_mod.trust_host_key(ssh_bin, keyscan_bin, keygen_bin, target_host)
        _import_ssh_agent_env()
        _systemctl_user("reload-or-restart", _ssh_unit(profile), check=False)
        return {**trusted, "status": _wait_ssh_status(manifest, profile)}, 0
    return {"error": f"Unsupported SSH operation: {op}"}, 2


def dynamic_vpn_control(manifest: dict, backend: str, profile: str, args: list[str]) -> tuple[dict, int]:
    if not args:
        return {"error": "Missing VPN operation"}, 2
    if backend == "ssh":
        return ssh_desktop_control(manifest, profile, args)
    op = args[0]
    req: dict = {"operation": "vpn", "name": profile, "backend": backend, "vpnOperation": op}
    long_timeout = False
    if backend == "ts":
        if op == "select-exit":
            if len(args) != 2:
                return {"error": "select-exit requires an exit node ID"}, 2
            req["id"] = args[1]
        elif len(args) != 1:
            return {"error": f"Unexpected arguments for {op}"}, 2
    elif backend == "wg":
        if op in ("exits", "select-working-exit"):
            if len(args) != 2:
                return {"error": f"{op} requires a country code"}, 2
            req["country"] = args[1]
            long_timeout = op == "select-working-exit"
        elif op == "select-exit":
            if len(args) != 3:
                return {"error": "select-exit requires country and hostname"}, 2
            req["country"] = args[1]
            req["hostname"] = args[2]
        elif len(args) != 1:
            return {"error": f"Unexpected arguments for {op}"}, 2
    else:
        return {"error": "Unsupported backend"}, 2

    reply = query_dynamicd(manifest, req, long_timeout=long_timeout)
    return reply, (1 if "error" in reply else 0)


def collect_autostart_targets(manifest: dict, live_dynamic: list[dict] | None = None,
                              xdg_state: dict | None = None) -> list[dict]:
    profiles = build_desktop_profiles(manifest, live_dynamic=live_dynamic, xdg_state=xdg_state)
    targets: list[dict] = []
    for prof in profiles:
        for app in prof.get("apps") or []:
            if not app.get("autostart"):
                continue
            targets.append({
                "profile": app["profile"],
                "backend": app["backend"],
                "appId": app["appId"],
                "startHidden": bool(app.get("startHidden", False)),
                "namespace": app.get("namespace") or prof.get("namespace"),
            })
    return targets


def run_autostart(manifest: dict, *, wait_timeout: float = 15.0,
                  netns_root: Path = Path("/run/netns"), spawn=subprocess.Popen) -> dict:
    deadline = time.monotonic() + max(0.0, wait_timeout)
    state = load_xdg_state()
    dyn_cfg = manifest.get("dynamic") or {}
    wants_dynamic = (
        bool(dyn_cfg.get("enabled"))
        and current_username() in (dyn_cfg.get("users") or [])
        and any(
            bool(app_cfg.get("enabled")) and bool(app_cfg.get("autostart"))
            for meta in (state.get("sandboxes") or {}).values()
            if isinstance(meta, dict)
            for app_cfg in (meta.get("apps") or {}).values()
            if isinstance(app_cfg, dict)
        )
    )
    live_dynamic = list_live_dynamic(manifest)
    while wants_dynamic and not live_dynamic and time.monotonic() < deadline:
        time.sleep(0.25)
        live_dynamic = list_live_dynamic(manifest)

    targets = collect_autostart_targets(manifest, live_dynamic=live_dynamic, xdg_state=state)
    running_keys: set[tuple[str, str, str]] = set()
    runtime_env = os.environ.get("XDG_RUNTIME_DIR", "")
    if runtime_env.startswith("/"):
        status_mod = _load_sibling("nslaunch_status", "nslaunch_status.py")
        for active in status_mod.active_apps(Path(runtime_env) / "nslaunch"):
            if active.app_id is not None:
                running_keys.add((active.profile, active.backend, active.app_id))

    launch_bin = manifest.get("launchBin") or "nslaunch"
    launched: list[dict] = []
    skipped: list[dict] = []
    for target in targets:
        key = (target["profile"], target["backend"], target["appId"])
        if key in running_keys:
            skipped.append({**target, "reason": "already-running"})
            continue
        namespace = target.get("namespace")
        if isinstance(namespace, str) and namespace:
            ns_path = netns_root / namespace
            while not ns_path.exists() and time.monotonic() < deadline:
                time.sleep(0.25)
            if not ns_path.exists():
                skipped.append({**target, "reason": "namespace-unavailable"})
                continue
        argv = [launch_bin]
        if target["startHidden"]:
            argv.append("--start-hidden")
        argv.extend([target["backend"], target["profile"], target["appId"]])
        spawn(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        launched.append(target)
    return {"launched": launched, "skipped": skipped}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("desktop-profiles")
    sub.add_parser("catalog")
    sub.add_parser("ssh-hosts")
    sub.add_parser("restore-targets")
    sub.add_parser("autostart")

    res = sub.add_parser("resolve-launch")
    res.add_argument("backend")
    res.add_argument("profile")
    res.add_argument("target_command")

    stop = sub.add_parser("stop-app")
    stop.add_argument("runtime", type=Path)
    stop.add_argument("profile")
    stop.add_argument("backend")
    stop.add_argument("app_id")

    vpn = sub.add_parser("vpn")
    vpn.add_argument("backend")
    vpn.add_argument("profile")
    vpn.add_argument("vpn_args", nargs="+")

    dyn = sub.add_parser("dynamic")
    dyn_sub = dyn.add_subparsers(dest="dyn_op", required=True)
    dyn_sub.add_parser("list")
    dc = dyn_sub.add_parser("create")
    dc.add_argument("--name", required=True)
    dc.add_argument("--backend", required=True, choices=("ts", "wg", "ssh"))
    dc.add_argument("--color", default=None)
    dc.add_argument("--apps-json", default=None)
    dc.add_argument("--ssh-host", default=None)
    dc.add_argument("--ssh-dns", default=None)
    dc.add_argument("--share-downloads", action=argparse.BooleanOptionalAction, default=None)
    dc.add_argument("--mounts-json", default=None)

    du = dyn_sub.add_parser("update")
    du.add_argument("--name", required=True)
    du.add_argument("--color", default=None)
    du.add_argument("--clear-color", action="store_true")
    du.add_argument("--apps-json", default=None)
    du.add_argument("--ssh-host", default=None)
    du.add_argument("--ssh-dns", default=None)
    du.add_argument("--share-downloads", action=argparse.BooleanOptionalAction, default=None)
    du.add_argument("--mounts-json", default=None)

    dd = dyn_sub.add_parser("destroy")
    dd.add_argument("--name", required=True)
    dd.add_argument("--delete-data", action="store_true")

    args = parser.parse_args()
    manifest = load_manifest(args.manifest)

    try:
        if args.command == "desktop-profiles":
            print(json.dumps(build_desktop_profiles(manifest)))
            return 0
        if args.command == "catalog":
            print(json.dumps(catalog_summary(manifest)))
            return 0
        if args.command == "ssh-hosts":
            ssh_mod = _load_sibling("nslaunch_ssh_tunnel", "ssh_tunnel.py")
            print(json.dumps({"hosts": ssh_mod.parse_ssh_config()}))
            return 0
        if args.command == "restore-targets":
            print(json.dumps(build_restore_targets(manifest)))
            return 0
        if args.command == "autostart":
            print(json.dumps(run_autostart(manifest)))
            return 0
        if args.command == "resolve-launch":
            result = resolve_dynamic_launch(manifest, args.backend, args.profile, args.target_command)
            if result is None:
                return 3
            print(json.dumps(result))
            return 0
        if args.command == "stop-app":
            count = stop_running_apps(args.runtime, args.profile, args.backend, args.app_id)
            print(json.dumps({"stopped": count}))
            return 0
        if args.command == "vpn":
            reply, rc = dynamic_vpn_control(manifest, args.backend, args.profile, args.vpn_args)
            print(json.dumps(reply))
            return rc
        if args.command == "dynamic":
            if args.dyn_op == "list":
                live = list_live_dynamic(manifest)
                profiles = [p for p in build_desktop_profiles(manifest, live) if p["source"] == "dynamic"]
                print(json.dumps({"sandboxes": profiles}))
                return 0
            if args.dyn_op == "create":
                apps_raw = json.loads(args.apps_json) if args.apps_json is not None else None
                mounts_raw = json.loads(args.mounts_json) if args.mounts_json is not None else None
                print(json.dumps(dynamic_create(
                    manifest, args.name, args.backend, args.color, apps_raw,
                    ssh_host=args.ssh_host, ssh_dns=args.ssh_dns,
                    share_downloads=args.share_downloads, mounts_raw=mounts_raw,
                )))
                return 0
            if args.dyn_op == "update":
                color_provided = args.color is not None or args.clear_color
                color_val = None if args.clear_color else args.color
                apps_provided = args.apps_json is not None
                apps_raw = json.loads(args.apps_json) if apps_provided else None
                mounts_provided = args.mounts_json is not None
                mounts_raw = json.loads(args.mounts_json) if mounts_provided else None
                print(json.dumps(dynamic_update(
                    manifest, args.name, color_provided, color_val, apps_provided, apps_raw,
                    ssh_host=args.ssh_host, ssh_dns=args.ssh_dns,
                    share_downloads=args.share_downloads,
                    mounts_provided=mounts_provided, mounts_raw=mounts_raw,
                )))
                return 0
            if args.dyn_op == "destroy":
                print(json.dumps(dynamic_destroy(manifest, args.name, args.delete_data)))
                return 0
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(json.dumps({"error": str(error)}))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
