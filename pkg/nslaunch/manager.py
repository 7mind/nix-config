#!/usr/bin/env python3
"""GTK4 + Libadwaita management UI for nslaunch sandboxes."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from ipaddress import IPv4Address
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import threading
import time


NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,23}$")
COLOR_PATTERN = re.compile(r"^#[0-9a-fA-F]{6}$")
MOUNT_ROOT = PurePosixPath("/mnt")
REGIONAL_INDICATOR_A = 0x1F1E6
REFRESH_SECONDS = 4
DEFAULT_PALETTE = [
    "#3584E4",
    "#26A269",
    "#E66100",
    "#9141AC",
    "#C01C28",
    "#2EC27E",
    "#E5A50A",
    "#63452C",
]

APP_CSS = """
.pill-badge {
    border-radius: 999px;
    padding: 2px 8px;
    font-size: 0.78em;
    font-weight: 600;
}
.badge-static {
    background-color: alpha(@window_fg_color, 0.10);
    color: alpha(@window_fg_color, 0.78);
}
.badge-dynamic {
    background-color: alpha(@accent_bg_color, 0.18);
    color: @accent_color;
}
.badge-running {
    background-color: alpha(@success_bg_color, 0.22);
    color: @success_color;
}
.badge-warning {
    background-color: alpha(@warning_bg_color, 0.22);
    color: @warning_color;
}
.badge-offline {
    background-color: alpha(@error_bg_color, 0.18);
    color: @error_color;
}
.perm-chip {
    border-radius: 6px;
    padding: 1px 6px;
    font-size: 0.76em;
    background-color: alpha(@window_fg_color, 0.08);
}
.swatch-button {
    min-width: 28px;
    min-height: 28px;
    padding: 3px;
    border-radius: 999px;
}
.swatch-button.selected {
    outline: 2px solid @accent_color;
    outline-offset: 2px;
}
.country-chip {
    padding: 6px 10px;
    border-radius: 8px;
}
.country-chip:checked {
    background-color: @accent_bg_color;
    color: @accent_fg_color;
}
.backend-card {
    padding: 10px 12px;
    border-radius: 10px;
}
"""


def flag_emoji(code: str) -> str:
    upper = (code or "").upper()
    if not re.fullmatch(r"[A-Z]{2}", upper):
        return upper
    return "".join(chr(REGIONAL_INDICATOR_A + ord(ch) - ord("A")) for ch in upper)


def format_relative_time(unix_ts: int | None, now: float | None = None) -> str:
    if not unix_ts or unix_ts <= 0:
        return "No handshake observed"
    current = time.time() if now is None else now
    delta = max(0, int(current - unix_ts))
    if delta < 60:
        rel = f"{delta}s ago"
    elif delta < 3600:
        rel = f"{delta // 60}m ago"
    elif delta < 86400:
        rel = f"{delta // 3600}h ago"
    else:
        rel = f"{delta // 86400}d ago"
    stamp = datetime.fromtimestamp(unix_ts).strftime("%Y-%m-%d %H:%M:%S")
    return f"{rel} ({stamp})"


def pick_unused_color(used_colors: set[str], palette: list[str] | None = None) -> str:
    choices = palette or DEFAULT_PALETTE
    used_upper = {c.upper() for c in used_colors if isinstance(c, str)}
    for color in choices:
        if color.upper() not in used_upper:
            return color.upper()
    return choices[0].upper()


def validate_sandbox_name(name: str, existing_names: set[str]) -> tuple[bool, str]:
    cleaned = name.strip()
    if not cleaned:
        return False, "Enter a sandbox name"
    if not NAME_PATTERN.fullmatch(cleaned):
        return False, "Use 1–24 lowercase letters, digits, or hyphens (start with letter or digit)"
    if cleaned in existing_names:
        return False, f"'{cleaned}' already exists"
    return True, ""


def hex_to_rgb(color: str | None) -> tuple[float, float, float]:
    if not color or not COLOR_PATTERN.fullmatch(color):
        return (0.55, 0.55, 0.58)
    return (
        int(color[1:3], 16) / 255.0,
        int(color[3:5], 16) / 255.0,
        int(color[5:7], 16) / 255.0,
    )


def validate_ssh_host_input(host: str) -> tuple[bool, str]:
    cleaned = (host or "").strip()
    if not cleaned:
        return False, "Enter an SSH host alias or hostname"
    if len(cleaned) > 255 or cleaned.startswith("-") or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        return False, "SSH host must not start with '-' or contain whitespace"
    return True, ""


def validate_dns_input(dns: str) -> tuple[bool, str]:
    cleaned = (dns or "").strip()
    if not cleaned:
        return True, ""
    try:
        IPv4Address(cleaned)
    except ValueError:
        return False, "DNS resolver must be a valid IPv4 address (e.g. 1.1.1.1)"
    return True, ""


def suggest_mount_target(source: str) -> str:
    cleaned = (source or "").strip().rstrip("/")
    if not cleaned or not cleaned.startswith("/"):
        return ""
    name = PurePosixPath(cleaned).name
    if not name or name in (".", "..") or any(ord(ch) < 32 for ch in name):
        return ""
    return str(MOUNT_ROOT / name)


def validate_mount_entry(source: str, target: str, existing_targets: list[str] | set[str],
                         *, check_exists: bool = False) -> tuple[bool, str]:
    src = (source or "").strip()
    tgt = (target or "").strip()
    if not src:
        return False, "Enter a host file or folder path"
    if not src.startswith("/") or any(ord(ch) < 32 for ch in src):
        return False, "Host path must be an absolute path"
    if check_exists:
        try:
            st = os.lstat(src)
        except OSError:
            return False, f"Host path does not exist: {src}"
        if stat.S_ISLNK(st.st_mode):
            return False, "Host path cannot be a symlink"
        if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
            return False, "Host path must be a regular file or directory"
    if not tgt:
        return False, "Enter a sandbox path under /mnt/…"
    if any(ord(ch) < 32 for ch in tgt):
        return False, "Sandbox path contains invalid characters"
    parsed = PurePosixPath(tgt)
    if str(parsed) != tgt or ".." in parsed.parts or parsed == MOUNT_ROOT or not parsed.is_relative_to(MOUNT_ROOT):
        return False, "Sandbox path must be a normalized path under /mnt/… (e.g. /mnt/docs)"
    for other in existing_targets:
        if not isinstance(other, str) or not other.startswith("/"):
            continue
        other_path = PurePosixPath(other)
        if parsed.is_relative_to(other_path) or other_path.is_relative_to(parsed):
            return False, f"Target overlaps existing mount: {other}"
    return True, ""


def backend_summary_label(profile: dict) -> str:
    parts = []
    if profile.get("tailscale"):
        parts.append("Tailscale")
    if profile.get("wireguard"):
        parts.append("NordVPN" if profile.get("nordvpn") else "WireGuard")
    if profile.get("ssh"):
        parts.append("SSH Proxy")
    if profile.get("netbird"):
        parts.append("NetBird")
    return " · ".join(parts) if parts else "Sandbox"


def summarize_vpn(profile: dict, ts_status: dict | None, wg_status: dict | None,
                  ssh_status: dict | None = None) -> tuple[str, str]:
    if profile.get("tailscale"):
        state = (ts_status or {}).get("state")
        if state == "Running":
            exit_info = (ts_status or {}).get("exit")
            choices = (ts_status or {}).get("choices") or []
            current = next((c["label"] for c in choices if exit_info and c["id"] == exit_info.get("id")), None)
            if exit_info and not exit_info.get("online", True):
                return f"Exit offline · {current or 'Unknown'}", "badge-warning"
            return (f"Connected · {current}" if current else "Connected"), "badge-running"
        if state in ("NeedsLogin", "NeedsMachineAuth"):
            return "Sign-in required", "badge-warning"
        if state == "Stopped":
            return "Disconnected", "badge-offline"
        if state == "Starting":
            return "Connecting…", "badge-warning"
        return "Status unavailable", "badge-offline"
    if profile.get("wireguard"):
        if not profile.get("nordvpn"):
            return "WireGuard configured", "badge-static"
        if not wg_status:
            return "Status unavailable", "badge-offline"
        kernel_peer = wg_status.get("kernelPeer") or {}
        selected = wg_status.get("selection")
        if isinstance(selected, dict) and selected.get("endpoint") == kernel_peer.get("endpoint"):
            peer_label = selected.get("hostname") or kernel_peer.get("endpoint") or "Active"
        else:
            peer_label = kernel_peer.get("endpoint") or "No peer"
        hs = wg_status.get("lastHandshakeUnix") or 0
        return (peer_label, "badge-running" if hs > 0 else "badge-static")
    if profile.get("ssh"):
        st = (ssh_status or {}).get("state") or "Disconnected"
        host = (ssh_status or {}).get("host") or profile.get("sshHost") or ""
        if st == "Connected":
            return (f"Connected · {host}" if host else "Connected"), "badge-running"
        if st in ("Connecting", "Reconnecting"):
            return (f"{st}… · {host}" if host else f"{st}…"), "badge-warning"
        if st == "HostKeyUnknown":
            return "Host key untrusted", "badge-warning"
        if st == "HostKeyChanged":
            return "Host key changed", "badge-offline"
        if st == "AuthFailed":
            return "Auth failed", "badge-offline"
        if st == "Error":
            return "Error", "badge-offline"
        return "Disconnected", "badge-offline"
    if profile.get("netbird"):
        return "NetBird configured", "badge-static"
    return "Unknown", "badge-static"


class BackendClient:
    def __init__(self, maint_bin: str, launch_bin: str):
        self.maint_bin = maint_bin
        self.launch_bin = launch_bin

    def _run_maint(self, *args: str, timeout: int = 30) -> dict | list:
        proc = subprocess.run(
            [self.maint_bin, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        stdout = (proc.stdout or "").strip()
        parsed = None
        if stdout:
            try:
                parsed = json.loads(stdout)
            except json.JSONDecodeError:
                parsed = None
        if proc.returncode != 0:
            if isinstance(parsed, dict) and parsed.get("error"):
                raise RuntimeError(str(parsed["error"]))
            stderr = (proc.stderr or "").strip()
            raise RuntimeError(stderr or f"Command failed: nsmaint {' '.join(args)}")
        return parsed if parsed is not None else {}

    def fetch_snapshot(self) -> dict:
        profiles = self._run_maint("desktop-profiles", timeout=15)
        if not isinstance(profiles, list):
            profiles = []
        try:
            catalog = self._run_maint("catalog", timeout=15)
            if not isinstance(catalog, dict):
                catalog = {"dynamicEnabled": False, "backends": [], "palette": DEFAULT_PALETTE, "apps": []}
        except RuntimeError:
            catalog = {"dynamicEnabled": False, "backends": [], "palette": DEFAULT_PALETTE, "apps": []}

        running_set: set[tuple[str, str, str]] = set()
        try:
            state = self._run_maint("desktop-restore-state", timeout=10)
            if isinstance(state, dict):
                for item in state.get("running") or []:
                    running_set.add((item["profile"], item["backend"], item["appId"]))
        except RuntimeError:
            pass

        ts_status: dict[str, dict | None] = {}
        wg_status: dict[str, dict | None] = {}
        ssh_status: dict[str, dict | None] = {}
        ssh_hosts: list[dict] = []

        def _query_ts(name: str):
            try:
                reply = self._run_maint("ts", name, "desktop", "status", timeout=10)
                return name, reply.get("status") if isinstance(reply, dict) else None
            except RuntimeError:
                return name, None

        def _query_wg(name: str):
            try:
                reply = self._run_maint("wg", name, "desktop", "status", timeout=10)
                return name, reply.get("status") if isinstance(reply, dict) else None
            except RuntimeError:
                return name, None

        def _query_ssh(name: str):
            try:
                reply = self._run_maint("ssh", name, "desktop", "status", timeout=10)
                return name, reply.get("status") if isinstance(reply, dict) else None
            except RuntimeError:
                return name, None

        def _query_ssh_hosts():
            try:
                reply = self._run_maint("ssh-hosts", timeout=10)
                return reply.get("hosts") if isinstance(reply, dict) and isinstance(reply.get("hosts"), list) else []
            except RuntimeError:
                return []

        with ThreadPoolExecutor(max_workers=6) as pool:
            ts_futs = [pool.submit(_query_ts, p["name"]) for p in profiles if p.get("tailscale")]
            wg_futs = [pool.submit(_query_wg, p["name"]) for p in profiles if p.get("wireguard") and p.get("nordvpn")]
            ssh_futs = [pool.submit(_query_ssh, p["name"]) for p in profiles if p.get("ssh")]
            hosts_fut = pool.submit(_query_ssh_hosts) if any(b.get("id") == "ssh" for b in catalog.get("backends") or []) or any(p.get("ssh") for p in profiles) else None
            for fut in ts_futs:
                name, st = fut.result()
                ts_status[name] = st
            for fut in wg_futs:
                name, st = fut.result()
                wg_status[name] = st
            for fut in ssh_futs:
                name, st = fut.result()
                ssh_status[name] = st
            if hosts_fut is not None:
                ssh_hosts = hosts_fut.result()

        return {
            "profiles": profiles,
            "catalog": catalog,
            "running": running_set,
            "tsStatus": ts_status,
            "wgStatus": wg_status,
            "sshStatus": ssh_status,
            "sshHosts": ssh_hosts,
        }

    def launch_app(self, backend: str, profile: str, app_id: str) -> None:
        subprocess.Popen(
            [self.launch_bin, backend, profile, app_id],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def stop_app(self, profile: str, backend: str, app_id: str) -> dict:
        res = self._run_maint("stop-app", profile, backend, app_id, timeout=10)
        return res if isinstance(res, dict) else {}

    def ts_action(self, profile: str, op: str, arg: str | None = None) -> dict:
        args = ["ts", profile, "desktop", op]
        if arg is not None:
            args.append(arg)
        res = self._run_maint(*args, timeout=45)
        return res if isinstance(res, dict) else {}

    def wg_countries(self, profile: str) -> list[dict]:
        res = self._run_maint("wg", profile, "desktop", "countries", timeout=25)
        if not isinstance(res, dict) or not isinstance(res.get("countries"), list):
            raise RuntimeError("NordVPN country list is unavailable")
        return res["countries"]

    def wg_find_exit(self, profile: str, country_code: str) -> dict:
        res = self._run_maint("wg", profile, "desktop", "select-working-exit", country_code, timeout=25 * 60)
        return res if isinstance(res, dict) else {}

    def wg_reset_exit(self, profile: str) -> dict:
        res = self._run_maint("wg", profile, "desktop", "apply-exit", timeout=30)
        return res if isinstance(res, dict) else {}

    def ssh_action(self, profile: str, op: str, *extra: str) -> dict:
        res = self._run_maint("ssh", profile, "desktop", op, *extra, timeout=30)
        return res if isinstance(res, dict) else {}

    def create_sandbox(self, name: str, backend: str, color: str | None, apps_cfg: dict,
                       *, ssh_host: str | None = None, ssh_dns: str | None = None,
                       share_downloads: bool = True, mounts: dict | None = None) -> dict:
        args = ["dynamic", "create", "--name", name, "--backend", backend, "--apps-json", json.dumps(apps_cfg)]
        args.append("--share-downloads" if share_downloads else "--no-share-downloads")
        if mounts is not None:
            args += ["--mounts-json", json.dumps(mounts)]
        if color:
            args += ["--color", color]
        if backend == "ssh":
            if ssh_host:
                args += ["--ssh-host", ssh_host]
            if ssh_dns:
                args += ["--ssh-dns", ssh_dns]
        res = self._run_maint(*args, timeout=60)
        return res if isinstance(res, dict) else {}

    def update_sandbox(self, name: str, *, color: str | None = None, clear_color: bool = False,
                       apps_cfg: dict | None = None, share_downloads: bool | None = None,
                       mounts: dict | None = None) -> dict:
        args = ["dynamic", "update", "--name", name]
        if clear_color:
            args.append("--clear-color")
        elif color is not None:
            args += ["--color", color]
        if apps_cfg is not None:
            args += ["--apps-json", json.dumps(apps_cfg)]
        if share_downloads is not None:
            args.append("--share-downloads" if share_downloads else "--no-share-downloads")
        if mounts is not None:
            args += ["--mounts-json", json.dumps(mounts)]
        res = self._run_maint(*args, timeout=20)
        return res if isinstance(res, dict) else {}

    def destroy_sandbox(self, name: str, delete_data: bool) -> dict:
        args = ["dynamic", "destroy", "--name", name]
        if delete_data:
            args.append("--delete-data")
        res = self._run_maint(*args, timeout=45)
        return res if isinstance(res, dict) else {}


def run_gui(argv: list[str]) -> int:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

    def make_color_dot(color: str | None, size: int = 14) -> Gtk.DrawingArea:
        area = Gtk.DrawingArea()
        area.set_content_width(size)
        area.set_content_height(size)
        area.set_valign(Gtk.Align.CENTER)
        r, g, b = hex_to_rgb(color)

        def _draw(_area, cr, width, height):
            radius = min(width, height) / 2.0 - 1.0
            cx, cy = width / 2.0, height / 2.0
            cr.arc(cx, cy, radius, 0, 6.283185307179586)
            cr.set_source_rgb(r, g, b)
            cr.fill_preserve()
            cr.set_source_rgba(0, 0, 0, 0.25)
            cr.set_line_width(1.0)
            cr.stroke()

        area.set_draw_func(_draw)
        return area

    def make_badge(text: str, *classes: str) -> Gtk.Label:
        label = Gtk.Label(label=text)
        label.set_valign(Gtk.Align.CENTER)
        label.add_css_class("pill-badge")
        for cls in classes:
            label.add_css_class(cls)
        return label

    def make_app_image(icon_ref: str, pixel_size: int = 28) -> Gtk.Image:
        if icon_ref and icon_ref.startswith("/") and os.path.exists(icon_ref):
            gicon = Gio.FileIcon.new(Gio.File.new_for_path(icon_ref))
            img = Gtk.Image.new_from_gicon(gicon)
        else:
            img = Gtk.Image.new_from_icon_name(icon_ref or "application-x-executable-symbolic")
        img.set_pixel_size(pixel_size)
        return img

    def rgba_to_hex(rgba: Gdk.RGBA) -> str:
        r = max(0, min(255, round(rgba.red * 255)))
        g = max(0, min(255, round(rgba.green * 255)))
        b = max(0, min(255, round(rgba.blue * 255)))
        return f"#{r:02X}{g:02X}{b:02X}"

    def hex_to_rgba(color: str | None) -> Gdk.RGBA:
        rgba = Gdk.RGBA()
        rgba.parse(color if color and COLOR_PATTERN.fullmatch(color) else "#3584E4")
        return rgba

    class ColorPickerStrip(Gtk.Box):
        def __init__(self, palette: list[str], initial_color: str | None, on_change):
            super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            self.set_valign(Gtk.Align.CENTER)
            self._color = (initial_color or palette[0]).upper()
            self._on_change = on_change
            self._buttons: dict[str, Gtk.Button] = {}
            self._suppress = False

            for hex_color in palette:
                norm = hex_color.upper()
                btn = Gtk.Button()
                btn.add_css_class("flat")
                btn.add_css_class("swatch-button")
                btn.set_tooltip_text(norm)
                btn.set_child(make_color_dot(norm, size=18))
                btn.connect("clicked", lambda _b, c=norm: self._select(c, notify=True))
                self.append(btn)
                self._buttons[norm] = btn

            self._dialog_btn = Gtk.ColorDialogButton.new(Gtk.ColorDialog(with_alpha=False))
            self._dialog_btn.set_tooltip_text("Choose custom colour")
            self._dialog_btn.set_rgba(hex_to_rgba(self._color))
            self._dialog_btn.connect("notify::rgba", self._on_custom_rgba)
            self.append(self._dialog_btn)
            self._sync_visuals()

        @property
        def color(self) -> str:
            return self._color

        def _sync_visuals(self) -> None:
            for norm, btn in self._buttons.items():
                if norm == self._color:
                    btn.add_css_class("selected")
                else:
                    btn.remove_css_class("selected")

        def _select(self, hex_color: str, *, notify: bool) -> None:
            norm = hex_color.upper()
            if norm == self._color and notify:
                return
            self._color = norm
            self._suppress = True
            try:
                self._dialog_btn.set_rgba(hex_to_rgba(norm))
            finally:
                self._suppress = False
            self._sync_visuals()
            if notify and self._on_change is not None:
                self._on_change(norm)

        def _on_custom_rgba(self, btn, _pspec) -> None:
            if self._suppress:
                return
            self._select(rgba_to_hex(btn.get_rgba()), notify=True)

    class AddMountDialog(Adw.Dialog):
        def __init__(self, parent_win: Gtk.Window, existing_targets: list[str], on_add):
            super().__init__(title="Add Mount", content_width=520, content_height=360)
            self._parent_win = parent_win
            self._existing_targets = list(existing_targets)
            self._on_add = on_add
            self._last_suggested = ""
            self._read_only = True

            toolbar = Adw.ToolbarView()
            header = Adw.HeaderBar()
            header.set_show_start_title_buttons(False)
            header.set_show_end_title_buttons(False)

            cancel_btn = Gtk.Button(label="Cancel")
            cancel_btn.connect("clicked", lambda _b: self.close())
            header.pack_start(cancel_btn)

            self._add_btn = Gtk.Button(label="Add")
            self._add_btn.add_css_class("suggested-action")
            self._add_btn.set_sensitive(False)
            self._add_btn.connect("clicked", lambda _b: self._submit())
            header.pack_end(self._add_btn)
            toolbar.add_top_bar(header)

            clamp = Adw.Clamp(maximum_size=480, margin_top=16, margin_bottom=20, margin_start=16, margin_end=16)
            body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)

            group = Adw.PreferencesGroup()
            self._src_row = Adw.EntryRow(title="Host path (file or folder)", use_markup=False)
            self._src_row.connect("changed", lambda _r: self._on_source_changed())

            folder_btn = Gtk.Button(label="Folder…", valign=Gtk.Align.CENTER)
            folder_btn.connect("clicked", lambda _b: self._pick_path(folder=True))
            file_btn = Gtk.Button(label="File…", valign=Gtk.Align.CENTER)
            file_btn.connect("clicked", lambda _b: self._pick_path(folder=False))
            self._src_row.add_suffix(folder_btn)
            self._src_row.add_suffix(file_btn)
            group.add(self._src_row)

            self._tgt_row = Adw.EntryRow(title="Sandbox path (under /mnt/…)", use_markup=False)
            self._tgt_row.connect("changed", lambda _r: self._validate())
            group.add(self._tgt_row)

            mode_row = Adw.ActionRow(
                title="Access mode",
                subtitle="Read-only is safest; read-write respects host file permissions",
                use_markup=False,
            )
            mode_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, valign=Gtk.Align.CENTER)
            mode_box.add_css_class("linked")
            self._ro_btn = Gtk.ToggleButton(label="Read-only (RO)", active=True)
            self._rw_btn = Gtk.ToggleButton(label="Read-write (RW)")
            self._rw_btn.set_group(self._ro_btn)
            self._ro_btn.connect("toggled", lambda b: setattr(self, "_read_only", b.get_active()))
            mode_box.append(self._ro_btn)
            mode_box.append(self._rw_btn)
            mode_row.add_suffix(mode_box)
            group.add(mode_row)
            body.append(group)

            self._error_label = Gtk.Label(label="", xalign=0, wrap=True)
            self._error_label.add_css_class("error")
            self._error_label.add_css_class("caption")
            body.append(self._error_label)

            note = Gtk.Label(
                label="Host source must be an existing regular file or directory (not a symlink). Sandbox targets must be normalized paths under /mnt/… without overlaps.",
                xalign=0,
                wrap=True,
            )
            note.add_css_class("dim-label")
            note.add_css_class("caption")
            body.append(note)

            clamp.set_child(body)
            toolbar.set_content(clamp)
            self.set_child(toolbar)
            self._validate()

        def _pick_path(self, *, folder: bool) -> None:
            chooser = Gtk.FileDialog(title="Choose Folder to Mount" if folder else "Choose File to Mount")

            def _finish(dialog, result):
                try:
                    gfile = dialog.select_folder_finish(result) if folder else dialog.open_finish(result)
                except GLib.Error:
                    return
                if gfile is not None and (path := gfile.get_path()):
                    self._src_row.set_text(path)

            if folder:
                chooser.select_folder(self._parent_win, None, _finish)
            else:
                chooser.open(self._parent_win, None, _finish)

        def _on_source_changed(self) -> None:
            cur_tgt = self._tgt_row.get_text().strip()
            suggested = suggest_mount_target(self._src_row.get_text())
            if suggested and (not cur_tgt or cur_tgt == self._last_suggested):
                self._last_suggested = suggested
                self._tgt_row.set_text(suggested)
            self._validate()

        def _validate(self) -> None:
            ok, msg = validate_mount_entry(
                self._src_row.get_text(),
                self._tgt_row.get_text(),
                self._existing_targets,
                check_exists=True,
            )
            self._error_label.set_text("" if ok else msg)
            self._add_btn.set_sensitive(ok)

        def _submit(self) -> None:
            src = self._src_row.get_text().strip()
            tgt = self._tgt_row.get_text().strip()
            ok, msg = validate_mount_entry(src, tgt, self._existing_targets, check_exists=True)
            if not ok:
                self._error_label.set_text(msg)
                self._add_btn.set_sensitive(False)
                return
            self.close()
            self._on_add(src, tgt, self._read_only)

    class CreateSandboxDialog(Adw.Dialog):
        def __init__(self, parent_win: "ManagerWindow", catalog: dict, existing_names: set[str],
                     used_colors: set[str], ssh_hosts: list[dict]):
            super().__init__(title="New Sandbox", content_width=540, content_height=660)
            self._parent_win = parent_win
            self._catalog = catalog
            self._existing_names = existing_names
            self._ssh_hosts = ssh_hosts
            self._backends = catalog.get("backends") or []
            self._selected_backend = self._backends[0]["id"] if self._backends else "wg"
            self._app_widgets: dict[str, dict] = {}
            self._catalog_apps: dict[str, dict] = {app["id"]: app for app in (catalog.get("apps") or [])}
            self._downloads_path: str = str(catalog.get("downloadsPath") or (Path.home() / "Downloads"))
            self._share_downloads: bool = True
            self._mounts: dict[str, list[dict[str, str]]] = {"readOnly": [], "readWrite": []}
            self._mount_rows: list[Gtk.Widget] = []
            self._busy = False

            toolbar = Adw.ToolbarView()
            header = Adw.HeaderBar()
            header.set_show_start_title_buttons(False)
            header.set_show_end_title_buttons(False)

            cancel_btn = Gtk.Button(label="Cancel")
            cancel_btn.connect("clicked", lambda _b: self.close())
            header.pack_start(cancel_btn)

            self._create_btn = Gtk.Button(label="Create")
            self._create_btn.add_css_class("suggested-action")
            self._create_btn.set_sensitive(False)
            self._create_btn.connect("clicked", lambda _b: self._submit())
            header.pack_end(self._create_btn)
            toolbar.add_top_bar(header)

            scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vscrollbar_policy=Gtk.PolicyType.AUTOMATIC)
            clamp = Adw.Clamp(maximum_size=480, margin_top=16, margin_bottom=24, margin_start=16, margin_end=16)
            body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)

            # Identity group
            ident_group = Adw.PreferencesGroup(title="Identity")
            self._name_row = Adw.EntryRow(title="Sandbox Name")
            self._name_row.connect("changed", lambda _r: self._validate())
            ident_group.add(self._name_row)

            self._validation_label = Gtk.Label(label="", xalign=0)
            self._validation_label.add_css_class("dim-label")
            self._validation_label.add_css_class("caption")
            self._validation_label.set_margin_start(4)
            self._validation_label.set_margin_top(4)

            color_row = Adw.ActionRow(title="Tray Colour", subtitle="Shown behind this sandbox's panel icons")
            palette = catalog.get("palette") or DEFAULT_PALETTE
            initial_color = pick_unused_color(used_colors, palette)
            self._color_strip = ColorPickerStrip(palette, initial_color, None)
            color_row.add_suffix(self._color_strip)
            ident_group.add(color_row)
            body.append(ident_group)
            body.append(self._validation_label)

            # VPN backend group
            vpn_group = Adw.PreferencesGroup(
                title="VPN Backend",
                description="Each dynamic sandbox runs in its own isolated network namespace and VPN tunnel.",
            )
            group_radio = None
            for backend in self._backends:
                row = Adw.ActionRow(title=backend["label"], subtitle=backend.get("description", ""))
                radio = Gtk.CheckButton()
                if group_radio is None:
                    group_radio = radio
                    radio.set_active(True)
                else:
                    radio.set_group(group_radio)
                radio.connect("toggled", self._on_backend_toggled, backend["id"])
                row.add_prefix(radio)
                row.set_activatable_widget(radio)
                vpn_group.add(row)
            body.append(vpn_group)

            # SSH Proxy target group (shown only when backend == 'ssh')
            self._ssh_group = Adw.PreferencesGroup(
                title="SSH Proxy Host",
                description="Pick a host from ~/.ssh/config or enter any [user@]hostname. Uses your ssh-agent and known_hosts; no remote software needed.",
            )
            self._ssh_host_row = Adw.EntryRow(title="SSH Host or Alias")
            self._ssh_host_row.connect("changed", lambda _r: self._validate())
            self._ssh_group.add(self._ssh_host_row)

            self._ssh_dns_row = Adw.EntryRow(title="DNS Resolver (IPv4 over SSH)")
            self._ssh_dns_row.set_text(str(catalog.get("sshDefaultDns") or "1.1.1.1"))
            self._ssh_dns_row.connect("changed", lambda _r: self._validate())
            self._ssh_group.add(self._ssh_dns_row)

            if self._ssh_hosts:
                hosts_exp = Adw.ExpanderRow(
                    title="Choose from ~/.ssh/config",
                    subtitle=f"{len(self._ssh_hosts)} configured host{'s' if len(self._ssh_hosts) != 1 else ''}",
                )
                search = Gtk.SearchEntry(placeholder_text="Filter SSH hosts…", margin_top=6, margin_bottom=6, margin_start=12, margin_end=12)
                host_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_bottom=8, margin_start=12, margin_end=12)

                def _render_ssh_hosts():
                    q = search.get_text().strip().lower()
                    while (ch := host_list.get_first_child()) is not None:
                        host_list.remove(ch)
                    for item in self._ssh_hosts:
                        alias = item["alias"]
                        detail_parts = []
                        if item.get("user"):
                            detail_parts.append(f"{item['user']}@")
                        if item.get("hostname"):
                            detail_parts.append(item["hostname"])
                        if item.get("port") and str(item["port"]) != "22":
                            detail_parts.append(f":{item['port']}")
                        detail = "".join(detail_parts)
                        if q and q not in alias.lower() and q not in detail.lower():
                            continue
                        hrow = Adw.ActionRow(title=alias, subtitle=detail)
                        pick_btn = Gtk.Button(label="Use", valign=Gtk.Align.CENTER)
                        pick_btn.connect("clicked", lambda _b, a=alias: self._ssh_host_row.set_text(a))
                        hrow.add_suffix(pick_btn)
                        host_list.append(hrow)

                search.connect("search-changed", lambda _e: _render_ssh_hosts())
                _render_ssh_hosts()
                hwrap = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
                hwrap.append(search)
                hwrap.append(host_list)
                hosts_exp.add_row(hwrap)
                self._ssh_group.add(hosts_exp)

            self._ssh_group.set_visible(self._selected_backend == "ssh")
            body.append(self._ssh_group)

            # Shared Folders & Mounts group
            self._mounts_group = Adw.PreferencesGroup(
                title="Shared Folders &amp; Mounts",
                description="Shared with every app in this sandbox. Host ~/Downloads is shared read-write by default.",
            )
            add_mount_btn = Gtk.Button(label="+ Add Mount…", valign=Gtk.Align.CENTER)
            add_mount_btn.connect("clicked", lambda _b: self._open_add_mount_dialog())
            self._mounts_group.set_header_suffix(add_mount_btn)

            self._dl_switch = Adw.SwitchRow(
                title="Share ~/Downloads (Read-Write)",
                subtitle=f"Mounts {self._downloads_path} at ~/Downloads by default",
                use_markup=False,
                active=True,
            )
            self._dl_switch.connect("notify::active", lambda sw, _p: setattr(self, "_share_downloads", sw.get_active()))
            self._mounts_group.add(self._dl_switch)
            body.append(self._mounts_group)
            self._rebuild_mount_rows()

            # Applications group
            apps_group = Adw.PreferencesGroup(
                title="Available Applications",
                description="Choose which catalog applications to expose in this sandbox.",
            )
            for app in catalog.get("apps") or []:
                app_id = app["id"]
                defaults = app.get("defaultPermissions") or {}
                exp = Adw.ExpanderRow(title=app["name"], use_markup=False)
                exp.add_prefix(make_app_image(app.get("icon", ""), pixel_size=24))
                enable_sw = Gtk.Switch(valign=Gtk.Align.CENTER, active=bool(app.get("defaultEnabled", False)))
                enable_sw.connect("notify::active", lambda _s, _p: self._validate())
                exp.add_suffix(enable_sw)

                audio_row = Adw.SwitchRow(title="Audio (PulseAudio & mic)", use_markup=False, active=bool(defaults.get("audio", False)))
                camera_row = Adw.SwitchRow(title="Camera (V4L2 webcams)", use_markup=False, active=bool(defaults.get("camera", False)))
                autostart_row = Adw.SwitchRow(
                    title="Autostart on login",
                    subtitle="Launch automatically when your desktop session starts",
                    use_markup=False,
                    active=False,
                )
                hidden_row = Adw.SwitchRow(
                    title="Start hidden",
                    subtitle="Minimize initial window to the top panel icon on autostart",
                    use_markup=False,
                    active=False,
                    sensitive=False,
                )
                autostart_row.connect(
                    "notify::active",
                    lambda sw, _p, hrow=hidden_row: hrow.set_sensitive(sw.get_active()),
                )
                exp.add_row(audio_row)
                exp.add_row(camera_row)
                exp.add_row(autostart_row)
                exp.add_row(hidden_row)
                apps_group.add(exp)
                self._app_widgets[app_id] = {
                    "enabled": enable_sw,
                    "audio": audio_row,
                    "camera": camera_row,
                    "autostart": autostart_row,
                    "startHidden": hidden_row,
                }
            body.append(apps_group)

            self._status_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.CENTER)
            self._spinner = Gtk.Spinner()
            self._status_label = Gtk.Label(label="")
            self._status_label.set_wrap(True)
            self._status_box.append(self._spinner)
            self._status_box.append(self._status_label)
            self._status_box.set_visible(False)
            body.append(self._status_box)

            clamp.set_child(body)
            scroll.set_child(clamp)
            toolbar.set_content(scroll)
            self.set_child(toolbar)
            self._validate()

        def _on_backend_toggled(self, radio: Gtk.CheckButton, backend_id: str) -> None:
            if radio.get_active():
                self._selected_backend = backend_id
                self._ssh_group.set_visible(backend_id == "ssh")
                self._validate()

        def _reserved_mount_targets(self) -> list[str]:
            targets = [m["target"] for m in self._mounts["readOnly"]] + [m["target"] for m in self._mounts["readWrite"]]
            for app_id, widgets in self._app_widgets.items():
                if widgets["enabled"].get_active():
                    for item in (self._catalog_apps.get(app_id) or {}).get("readOnlyMounts") or []:
                        if isinstance(item, dict) and item.get("target"):
                            targets.append(item["target"])
            return targets

        def _open_add_mount_dialog(self) -> None:
            def _on_add(src: str, tgt: str, read_only: bool) -> None:
                key = "readOnly" if read_only else "readWrite"
                self._mounts[key].append({"source": src, "target": tgt})
                self._rebuild_mount_rows()
                self._validate()

            dlg = AddMountDialog(self._parent_win, self._reserved_mount_targets(), _on_add)
            dlg.present(self._parent_win)

        def _rebuild_mount_rows(self) -> None:
            for row in self._mount_rows:
                self._mounts_group.remove(row)
            self._mount_rows.clear()
            combined = [
                ("readOnly", idx, item) for idx, item in enumerate(self._mounts["readOnly"])
            ] + [
                ("readWrite", idx, item) for idx, item in enumerate(self._mounts["readWrite"])
            ]
            for key, idx, item in combined:
                is_ro = key == "readOnly"
                row = Adw.ActionRow(title=item["target"], subtitle=item["source"], use_markup=False)
                suffix = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
                suffix.append(make_badge("RO" if is_ro else "RW", "badge-static" if is_ro else "badge-warning"))
                toggle_btn = Gtk.Button(label="Switch to RW" if is_ro else "Switch to RO")
                toggle_btn.connect("clicked", lambda _b, k=key, i=idx: self._toggle_mount_mode(k, i))
                suffix.append(toggle_btn)
                del_btn = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text="Remove mount")
                del_btn.add_css_class("flat")
                del_btn.connect("clicked", lambda _b, k=key, i=idx: self._remove_mount(k, i))
                suffix.append(del_btn)
                row.add_suffix(suffix)
                self._mounts_group.add(row)
                self._mount_rows.append(row)

        def _toggle_mount_mode(self, key: str, idx: int) -> None:
            other = "readWrite" if key == "readOnly" else "readOnly"
            item = self._mounts[key].pop(idx)
            self._mounts[other].append(item)
            self._rebuild_mount_rows()

        def _remove_mount(self, key: str, idx: int) -> None:
            self._mounts[key].pop(idx)
            self._rebuild_mount_rows()
            self._validate()

        def _collect_apps(self) -> dict:
            result = {}
            for app_id, widgets in self._app_widgets.items():
                result[app_id] = {
                    "enabled": widgets["enabled"].get_active(),
                    "permissions": {
                        "audio": widgets["audio"].get_active(),
                        "camera": widgets["camera"].get_active(),
                    },
                    "autostart": widgets["autostart"].get_active(),
                    "startHidden": widgets["startHidden"].get_active(),
                }
            return result

        def _validate(self) -> None:
            if self._busy:
                self._create_btn.set_sensitive(False)
                return
            ok, msg = validate_sandbox_name(self._name_row.get_text(), self._existing_names)
            any_app = any(w["enabled"].get_active() for w in self._app_widgets.values())
            mount_err = ""
            app_reserved: list[str] = []
            for app_id, w in self._app_widgets.items():
                if w["enabled"].get_active():
                    for item in (self._catalog_apps.get(app_id) or {}).get("readOnlyMounts") or []:
                        if isinstance(item, dict) and item.get("target"):
                            app_reserved.append(item["target"])
            seen_targets = list(app_reserved)
            for item in self._mounts["readOnly"] + self._mounts["readWrite"]:
                mok, mmsg = validate_mount_entry(item["source"], item["target"], seen_targets)
                if not mok:
                    mount_err = mmsg
                    break
                seen_targets.append(item["target"])
            if not ok:
                self._validation_label.set_text(msg)
                self._create_btn.set_sensitive(False)
            elif self._selected_backend == "ssh" and not validate_ssh_host_input(self._ssh_host_row.get_text())[0]:
                self._validation_label.set_text(validate_ssh_host_input(self._ssh_host_row.get_text())[1])
                self._create_btn.set_sensitive(False)
            elif self._selected_backend == "ssh" and not validate_dns_input(self._ssh_dns_row.get_text())[0]:
                self._validation_label.set_text(validate_dns_input(self._ssh_dns_row.get_text())[1])
                self._create_btn.set_sensitive(False)
            elif mount_err:
                self._validation_label.set_text(mount_err)
                self._create_btn.set_sensitive(False)
            elif not any_app:
                self._validation_label.set_text("Select at least one application")
                self._create_btn.set_sensitive(False)
            else:
                self._validation_label.set_text("")
                self._create_btn.set_sensitive(bool(self._backends))

        def _submit(self) -> None:
            if self._busy:
                return
            name = self._name_row.get_text().strip()
            backend = self._selected_backend
            color = self._color_strip.color
            apps_cfg = self._collect_apps()
            ssh_host = self._ssh_host_row.get_text().strip() if backend == "ssh" else None
            ssh_dns = self._ssh_dns_row.get_text().strip() if backend == "ssh" else None
            share_downloads = self._share_downloads
            mounts = {
                "readOnly": [dict(m) for m in self._mounts["readOnly"]],
                "readWrite": [dict(m) for m in self._mounts["readWrite"]],
            }

            self._busy = True
            self._create_btn.set_sensitive(False)
            self._status_box.set_visible(True)
            self._spinner.start()
            self._status_label.set_text(f"Creating sandbox '{name}' and starting network namespace…")

            def _worker():
                try:
                    self._parent_win.client.create_sandbox(
                        name, backend, color, apps_cfg, ssh_host=ssh_host, ssh_dns=ssh_dns,
                        share_downloads=share_downloads, mounts=mounts,
                    )
                    GLib.idle_add(self._on_created, name, None)
                except Exception as error:
                    GLib.idle_add(self._on_created, name, str(error))

            threading.Thread(target=_worker, daemon=True).start()

        def _on_created(self, name: str, error: str | None) -> bool:
            self._busy = False
            self._spinner.stop()
            if error:
                self._status_label.set_text(error)
                self._validate()
                return GLib.SOURCE_REMOVE
            self.close()
            self._parent_win.on_sandbox_created(name)
            return GLib.SOURCE_REMOVE

    class ManagerWindow(Adw.ApplicationWindow):
        def __init__(self, app: Adw.Application, client: BackendClient):
            super().__init__(application=app, title="Sandboxes", default_width=960, default_height=680)
            self.client = client
            self._snapshot: dict = {
                "profiles": [],
                "catalog": {"dynamicEnabled": False, "backends": [], "palette": DEFAULT_PALETTE, "apps": []},
                "running": set(),
                "tsStatus": {},
                "wgStatus": {},
                "sshStatus": {},
                "sshHosts": [],
            }
            self._selected_name: str | None = None
            self._pending_select: str | None = None
            self._pending_new: bool = False
            self._refreshing = False
            self._busy_profiles: set[str] = set()
            self._countries_cache: list[dict] | None = None
            self._selected_country: dict[str, dict] = {}
            self._nord_filter: dict[str, str] = {}
            self._ts_filter: dict[str, str] = {}
            self._ts_auth_urls: dict[str, str] = {}
            self._status_messages: dict[str, str] = {}
            self._detail_signature: str | None = None

            self._toast_overlay = Adw.ToastOverlay()
            self._split = Adw.NavigationSplitView(min_sidebar_width=270, max_sidebar_width=340)

            # Sidebar
            sidebar_toolbar = Adw.ToolbarView()
            sidebar_header = Adw.HeaderBar()
            self._new_btn = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="Create dynamic sandbox")
            self._new_btn.add_css_class("suggested-action")
            self._new_btn.set_visible(False)
            self._new_btn.connect("clicked", lambda _b: self.open_create_dialog())
            sidebar_header.pack_start(self._new_btn)

            refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Refresh status")
            refresh_btn.connect("clicked", lambda _b: self.trigger_refresh())
            sidebar_header.pack_end(refresh_btn)
            sidebar_toolbar.add_top_bar(sidebar_header)

            sidebar_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
            self._sidebar_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
            self._sidebar_list.add_css_class("navigation-sidebar")
            self._sidebar_list.connect("row-selected", self._on_row_selected)
            sidebar_scroll.set_child(self._sidebar_list)
            sidebar_toolbar.set_content(sidebar_scroll)
            self._sidebar_page = Adw.NavigationPage.new(sidebar_toolbar, "Sandboxes")

            # Content
            content_toolbar = Adw.ToolbarView()
            self._content_header = Adw.HeaderBar()
            self._content_title = Adw.WindowTitle(title="Sandboxes", subtitle="")
            self._content_header.set_title_widget(self._content_title)
            content_toolbar.add_top_bar(self._content_header)

            self._detail_stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
            self._empty_status = Adw.StatusPage(
                icon_name="security-high-symbolic",
                title="No Sandbox Selected",
                description="Select a sandbox from the sidebar or create a dynamic one.",
            )
            self._detail_stack.add_named(self._empty_status, "empty")

            self._detail_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.AUTOMATIC)
            self._detail_clamp = Adw.Clamp(maximum_size=760, margin_top=18, margin_bottom=28, margin_start=18, margin_end=18)
            self._detail_scroll.set_child(self._detail_clamp)
            self._detail_stack.add_named(self._detail_scroll, "detail")

            content_toolbar.set_content(self._detail_stack)
            self._content_page = Adw.NavigationPage.new(content_toolbar, "Sandbox")

            self._split.set_sidebar(self._sidebar_page)
            self._split.set_content(self._content_page)
            self._toast_overlay.set_child(self._split)
            self.set_content(self._toast_overlay)

            self._timer_id = GLib.timeout_add_seconds(REFRESH_SECONDS, self._on_poll_tick)
            self.connect("close-request", self._on_close_request)
            self.trigger_refresh()

        def pause_polling(self) -> None:
            if self._timer_id:
                GLib.Source.remove(self._timer_id)
                self._timer_id = 0

        def resume_polling(self) -> None:
            if not self._timer_id:
                self._timer_id = GLib.timeout_add_seconds(REFRESH_SECONDS, self._on_poll_tick)
            self.trigger_refresh()

        def _on_close_request(self, _win) -> bool:
            self.pause_polling()
            return False

        def show_toast(self, message: str) -> None:
            self._toast_overlay.add_toast(Adw.Toast.new(message))

        def select_sandbox(self, name: str) -> None:
            self._pending_select = name
            profiles = self._snapshot.get("profiles") or []
            if any(p["name"] == name for p in profiles):
                self._selected_name = name
                self._pending_select = None
                self._render_sidebar()
                self._render_detail(force=True)

        def request_create_dialog(self) -> None:
            catalog = self._snapshot.get("catalog") or {}
            if catalog.get("dynamicEnabled"):
                self.open_create_dialog()
            else:
                self._pending_new = True
                self.trigger_refresh()

        def open_create_dialog(self) -> None:
            catalog = self._snapshot.get("catalog") or {}
            if not catalog.get("dynamicEnabled"):
                self.show_toast("Dynamic sandboxes are not enabled in NixOS configuration")
                return
            profiles = self._snapshot.get("profiles") or []
            existing = {p["name"] for p in profiles}
            used_colors = {p.get("trayColor") for p in profiles if p.get("trayColor")}
            ssh_hosts = self._snapshot.get("sshHosts") or []
            dialog = CreateSandboxDialog(self, catalog, existing, used_colors, ssh_hosts)
            dialog.present(self)

        def on_sandbox_created(self, name: str) -> None:
            self._selected_name = name
            self._pending_select = name
            self.show_toast(f"Sandbox '{name}' created")
            self.trigger_refresh(force_detail=True)

        def _on_poll_tick(self) -> bool:
            if self.is_visible() and not self._refreshing:
                self.trigger_refresh()
            return GLib.SOURCE_CONTINUE

        def trigger_refresh(self, *, force_detail: bool = False) -> None:
            if self._refreshing:
                return
            self._refreshing = True

            def _worker():
                try:
                    snap = self.client.fetch_snapshot()
                    GLib.idle_add(self._apply_snapshot, snap, force_detail, None)
                except Exception as error:
                    GLib.idle_add(self._apply_snapshot, None, force_detail, str(error))

            threading.Thread(target=_worker, daemon=True).start()

        def _apply_snapshot(self, snap: dict | None, force_detail: bool, error: str | None) -> bool:
            self._refreshing = False
            if error is not None or snap is None:
                self.show_toast(error or "Could not refresh sandboxes")
                return GLib.SOURCE_REMOVE

            self._snapshot = snap
            catalog = snap.get("catalog") or {}
            self._new_btn.set_visible(bool(catalog.get("dynamicEnabled")))

            profiles = snap.get("profiles") or []
            names = [p["name"] for p in profiles]
            if self._pending_select and self._pending_select in names:
                self._selected_name = self._pending_select
                self._pending_select = None
                force_detail = True
            elif self._selected_name not in names:
                self._selected_name = names[0] if names else None
                force_detail = True

            # Clear stale auth URLs once Tailscale connects
            for name, status in (snap.get("tsStatus") or {}).items():
                if status and status.get("state") == "Running":
                    self._ts_auth_urls.pop(name, None)

            self._render_sidebar()
            self._render_detail(force=force_detail)

            if self._pending_new:
                self._pending_new = False
                if catalog.get("dynamicEnabled"):
                    self.open_create_dialog()
            return GLib.SOURCE_REMOVE

        def _render_sidebar(self) -> None:
            while (child := self._sidebar_list.get_first_child()) is not None:
                self._sidebar_list.remove(child)

            profiles = self._snapshot.get("profiles") or []
            running = self._snapshot.get("running") or set()
            ts_map = self._snapshot.get("tsStatus") or {}
            wg_map = self._snapshot.get("wgStatus") or {}
            ssh_map = self._snapshot.get("sshStatus") or {}

            selected_row = None
            for prof in profiles:
                name = prof["name"]
                row = Gtk.ListBoxRow()
                row._sandbox_name = name

                outer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10, margin_top=8, margin_bottom=8, margin_start=8, margin_end=8)
                outer.append(make_color_dot(prof.get("trayColor"), size=14))

                col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
                top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                title = Gtk.Label(label=name, xalign=0, hexpand=True)
                title.add_css_class("heading")
                title.set_ellipsize(Pango.EllipsizeMode.END)
                top.append(title)

                src_badge = make_badge(
                    "Dynamic" if prof.get("source") == "dynamic" else "Static",
                    "badge-dynamic" if prof.get("source") == "dynamic" else "badge-static",
                )
                top.append(src_badge)

                run_count = sum(1 for (p_name, _b, _a) in running if p_name == name)
                if run_count > 0:
                    top.append(make_badge(f"{run_count} running", "badge-running"))
                col.append(top)

                vpn_text, _ = summarize_vpn(prof, ts_map.get(name), wg_map.get(name), ssh_map.get(name))
                sub = Gtk.Label(label=f"{backend_summary_label(prof)} · {vpn_text}", xalign=0)
                sub.add_css_class("dim-label")
                sub.add_css_class("caption")
                sub.set_ellipsize(Pango.EllipsizeMode.END)
                col.append(sub)

                outer.append(col)
                row.set_child(outer)
                self._sidebar_list.append(row)
                if name == self._selected_name:
                    selected_row = row

            if selected_row is not None:
                self._sidebar_list.select_row(selected_row)

        def _on_row_selected(self, _listbox, row) -> None:
            if row is None:
                return
            name = getattr(row, "_sandbox_name", None)
            if name and name != self._selected_name:
                self._selected_name = name
                self._render_detail(force=True)

        def _find_profile(self, name: str | None) -> dict | None:
            if not name:
                return None
            return next((p for p in self._snapshot.get("profiles") or [] if p["name"] == name), None)

        def _render_detail(self, *, force: bool = False) -> None:
            prof = self._find_profile(self._selected_name)
            if prof is None:
                self._content_title.set_title("Sandboxes")
                self._content_title.set_subtitle("")
                self._detail_stack.set_visible_child_name("empty")
                self._detail_signature = None
                return

            name = prof["name"]
            running = sorted(item for item in (self._snapshot.get("running") or set()) if item[0] == name)
            ts_status = (self._snapshot.get("tsStatus") or {}).get(name)
            wg_status = (self._snapshot.get("wgStatus") or {}).get(name)
            ssh_status = (self._snapshot.get("sshStatus") or {}).get(name)
            busy = name in self._busy_profiles
            sig = json.dumps(
                [prof, running, ts_status, wg_status, ssh_status, busy,
                 self._ts_auth_urls.get(name), self._status_messages.get(name),
                 self._selected_country.get(name), self._countries_cache is not None],
                sort_keys=True,
            )
            if not force and sig == self._detail_signature:
                return
            self._detail_signature = sig

            is_dynamic = prof.get("source") == "dynamic"
            self._content_title.set_title(name)
            self._content_title.set_subtitle(
                f"{'Dynamic sandbox' if is_dynamic else 'Declarative NixOS profile'} · {backend_summary_label(prof)}"
            )
            self._detail_stack.set_visible_child_name("detail")

            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=22)
            box.append(self._build_overview_group(prof, ts_status, wg_status, ssh_status))
            box.append(self._build_apps_group(prof))
            if prof.get("tailscale"):
                box.append(self._build_tailscale_group(prof, ts_status, busy))
            if prof.get("wireguard"):
                box.append(self._build_wireguard_group(prof, wg_status, busy))
            if prof.get("ssh"):
                box.append(self._build_ssh_group(prof, ssh_status, busy))
            if prof.get("netbird"):
                nb_group = Adw.PreferencesGroup(title="NetBird")
                nb_group.add(Adw.ActionRow(
                    title="NetBird configured",
                    subtitle=f"Manage via CLI: sudo nsmaint nb {name} status|login|apply-exit",
                ))
                box.append(nb_group)
            if is_dynamic:
                box.append(self._build_mounts_group(prof, busy))
                box.append(self._build_dynamic_config_group(prof, busy))
                box.append(self._build_danger_group(prof, busy))
            else:
                box.append(self._build_declarative_mounts_group(prof))
                note = Gtk.Label(
                    label=f"Structure, colour, mounts, and applications are managed declaratively in NixOS (smind.nslaunch.profiles.{name}).",
                    xalign=0,
                    wrap=True,
                )
                note.add_css_class("dim-label")
                note.add_css_class("caption")
                box.append(note)

            self._detail_clamp.set_child(box)

        def _build_overview_group(self, prof: dict, ts_status: dict | None, wg_status: dict | None,
                                  ssh_status: dict | None = None) -> Adw.PreferencesGroup:
            name = prof["name"]
            group = Adw.PreferencesGroup(title="Overview")
            vpn_label, vpn_cls = summarize_vpn(prof, ts_status, wg_status, ssh_status)
            home_path = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local/share")) / "nslaunch/profiles" / name / "home"

            row = Adw.ActionRow(title=name, subtitle=f"Sandbox home: {home_path}")
            row.add_prefix(make_color_dot(prof.get("trayColor"), size=20))
            badges = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
            badges.append(make_badge("Dynamic" if prof.get("source") == "dynamic" else "Declarative",
                                     "badge-dynamic" if prof.get("source") == "dynamic" else "badge-static"))
            badges.append(make_badge(vpn_label, vpn_cls))
            row.add_suffix(badges)
            group.add(row)
            return group

        def _build_apps_group(self, prof: dict) -> Adw.PreferencesGroup:
            name = prof["name"]
            running = self._snapshot.get("running") or set()
            group = Adw.PreferencesGroup(title="Applications")
            apps = prof.get("apps") or []
            if not apps:
                group.add(Adw.ActionRow(title="No applications enabled", subtitle="Enable applications in Configuration below."))
                return group

            backends = {a["backend"] for a in apps}
            for target in apps:
                app_id = target["appId"]
                backend = target["backend"]
                is_running = (name, backend, app_id) in running
                title = f"{target['app']} ({backend.upper()})" if len(backends) > 1 else target["app"]

                perms = target.get("permissions") or {}
                perm_parts = []
                if perms.get("audio"):
                    perm_parts.append("Audio")
                if perms.get("camera"):
                    perm_parts.append("Camera")
                subtitle = "Running" if is_running else "Stopped"
                if perm_parts:
                    subtitle += " · " + ", ".join(perm_parts)
                if target.get("autostart"):
                    subtitle += " · Autostart (hidden)" if target.get("startHidden") else " · Autostart"

                row = Adw.ActionRow(title=title, subtitle=subtitle, use_markup=False)
                row.add_prefix(make_app_image(target.get("icon", ""), pixel_size=28))

                actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
                if is_running:
                    actions.append(make_badge("Running", "badge-running"))
                launch_btn = Gtk.Button(label="Open" if is_running else "Launch")
                if not is_running:
                    launch_btn.add_css_class("suggested-action")
                launch_btn.connect("clicked", lambda _b, t=target: self._launch_app(t))
                actions.append(launch_btn)
                if is_running:
                    stop_btn = Gtk.Button(label="Stop")
                    stop_btn.add_css_class("destructive-action")
                    stop_btn.connect("clicked", lambda _b, t=target: self._stop_app(t))
                    actions.append(stop_btn)

                row.add_suffix(actions)
                group.add(row)
            return group

        def _build_tailscale_group(self, prof: dict, status: dict | None, busy: bool) -> Adw.PreferencesGroup:
            name = prof["name"]
            is_dynamic = prof.get("source") == "dynamic"
            group = Adw.PreferencesGroup(title="Tailscale VPN")
            state = (status or {}).get("state")

            state_text = {
                "Running": "Connected",
                "Stopped": "Disconnected · offline (fail-closed)",
                "NeedsLogin": "Sign-in required",
                "NeedsMachineAuth": "Machine authorization required",
                "Starting": "Connecting…",
            }.get(state, "Tailscale status unavailable")

            status_row = Adw.ActionRow(title="Connection", subtitle=state_text)
            btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
            if busy:
                sp = Gtk.Spinner(spinning=True)
                btn_box.append(sp)
            if state in ("NeedsLogin", "NeedsMachineAuth") and is_dynamic:
                login_btn = Gtk.Button(label="Sign in…", sensitive=not busy)
                login_btn.add_css_class("suggested-action")
                login_btn.connect("clicked", lambda _b: self._ts_login(name))
                btn_box.append(login_btn)
            elif state == "Stopped":
                conn_btn = Gtk.Button(label="Connect", sensitive=not busy)
                conn_btn.add_css_class("suggested-action")
                conn_btn.connect("clicked", lambda _b: self._ts_action(name, "connect"))
                btn_box.append(conn_btn)
            elif state == "Running":
                reconn_btn = Gtk.Button(label="Reconnect", sensitive=not busy)
                reconn_btn.connect("clicked", lambda _b: self._ts_action(name, "reconnect"))
                btn_box.append(reconn_btn)
                disc_btn = Gtk.Button(label="Disconnect", sensitive=not busy)
                disc_btn.connect("clicked", lambda _b: self._ts_action(name, "disconnect"))
                btn_box.append(disc_btn)
            status_row.add_suffix(btn_box)
            group.add(status_row)

            if state in ("NeedsLogin", "NeedsMachineAuth") and not is_dynamic:
                group.add(Adw.ActionRow(
                    title="Enrollment required",
                    subtitle=f"Run: sudo nsmaint ts {name} login   (or enroll)",
                ))

            auth_url = self._ts_auth_urls.get(name)
            if auth_url and state != "Running":
                auth_row = Adw.ActionRow(title="Tailscale Sign-in Link", subtitle=auth_url)
                auth_btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
                open_btn = Gtk.Button(label="Open in Browser")
                open_btn.add_css_class("suggested-action")
                open_btn.connect("clicked", lambda _b, u=auth_url: Gtk.UriLauncher(uri=u).launch(self, None, None, None))
                copy_btn = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy URL")
                copy_btn.connect("clicked", lambda _b, u=auth_url: self._copy_text(u))
                auth_btns.append(open_btn)
                auth_btns.append(copy_btn)
                auth_row.add_suffix(auth_btns)
                group.add(auth_row)

            if state == "Running" and status:
                choices = status.get("choices") or []
                current_exit = status.get("exit")
                default_exit = status.get("defaultExit") or ""
                current_choice = next((c for c in choices if current_exit and c["id"] == current_exit.get("id")), None)
                exit_sub = (current_choice["label"] if current_choice else "Not confirmed")
                if current_exit and not current_exit.get("online", True):
                    exit_sub += " (offline)"

                exp = Adw.ExpanderRow(title="Exit Node", subtitle=exit_sub)
                if not choices:
                    exp.add_row(Adw.ActionRow(title="No exit nodes offered by tailnet"))
                else:
                    search = Gtk.SearchEntry(placeholder_text="Filter exit nodes…", margin_top=6, margin_bottom=6, margin_start=12, margin_end=12)
                    search.set_text(self._ts_filter.get(name, ""))
                    list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_bottom=8, margin_start=12, margin_end=12)

                    def _render_exits():
                        q = search.get_text().strip().lower()
                        self._ts_filter[name] = search.get_text()
                        while (ch := list_box.get_first_child()) is not None:
                            list_box.remove(ch)
                        for peer in choices:
                            if q and q not in peer["label"].lower() and q not in peer["address"].lower():
                                continue
                            is_cur = bool(current_exit and peer["id"] == current_exit.get("id"))
                            is_def = default_exit in (peer["address"], peer["label"], peer["label"].split(".")[0]) if default_exit else False
                            tags = []
                            if is_cur:
                                tags.append("Current")
                            if is_def:
                                tags.append("Default")
                            if not peer.get("online"):
                                tags.append("Offline")
                            row = Adw.ActionRow(title=peer["label"], subtitle=" · ".join(tags) if tags else peer["address"])
                            sel_btn = Gtk.Button(
                                label="Active" if is_cur else "Select",
                                valign=Gtk.Align.CENTER,
                                sensitive=not busy and bool(peer.get("online")) and not is_cur,
                            )
                            sel_btn.connect("clicked", lambda _b, pid=peer["id"]: self._ts_action(name, "select-exit", pid))
                            row.add_suffix(sel_btn)
                            list_box.append(row)

                    search.connect("search-changed", lambda _e: _render_exits())
                    _render_exits()
                    wrapper = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
                    wrapper.append(search)
                    wrapper.append(list_box)
                    exp.add_row(wrapper)
                group.add(exp)
            return group

        def _build_wireguard_group(self, prof: dict, status: dict | None, busy: bool) -> Adw.PreferencesGroup:
            name = prof["name"]
            nord = bool(prof.get("nordvpn"))
            group = Adw.PreferencesGroup(title="WireGuard · NordVPN" if nord else "WireGuard VPN")
            if not nord:
                group.add(Adw.ActionRow(
                    title="WireGuard configured",
                    subtitle=f"Manage via CLI: sudo nsmaint wg {name} status|apply-exit",
                ))
                return group

            kernel_peer = (status or {}).get("kernelPeer") or {}
            selected = (status or {}).get("selection")
            peer_label = "Status unavailable"
            if status:
                if isinstance(selected, dict) and selected.get("endpoint") == kernel_peer.get("endpoint"):
                    peer_label = f"{selected.get('hostname')} ({kernel_peer.get('endpoint')})"
                else:
                    peer_label = kernel_peer.get("endpoint") or "None observed"
            hs_text = format_relative_time((status or {}).get("lastHandshakeUnix")) if status else ""

            peer_row = Adw.ActionRow(title="Active Peer", subtitle=f"{peer_label}\nLast handshake: {hs_text}" if hs_text else peer_label)
            if prof.get("source") == "dynamic":
                reset_btn = Gtk.Button(label="Default Exit", valign=Gtk.Align.CENTER, sensitive=not busy)
                reset_btn.connect("clicked", lambda _b: self._wg_reset_exit(name))
                peer_row.add_suffix(reset_btn)
            group.add(peer_row)

            # Country picker inside clean container
            picker_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=10, margin_bottom=10, margin_start=12, margin_end=12)
            top_controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            search = Gtk.SearchEntry(placeholder_text="Filter NordVPN country by name or code…", hexpand=True)
            search.set_text(self._nord_filter.get(name, ""))
            find_btn = Gtk.Button(label="Find Working Exit", sensitive=False)
            find_btn.add_css_class("suggested-action")
            top_controls.append(search)
            top_controls.append(find_btn)
            picker_box.append(top_controls)

            status_msg = Gtk.Label(label=self._status_messages.get(name, ""), xalign=0, wrap=True)
            status_msg.add_css_class("dim-label")
            status_msg.set_visible(bool(status_msg.get_text()))
            picker_box.append(status_msg)

            flow = Gtk.FlowBox(
                selection_mode=Gtk.SelectionMode.NONE,
                max_children_per_line=5,
                min_children_per_line=2,
                row_spacing=6,
                column_spacing=6,
                homogeneous=True,
            )
            picker_box.append(flow)

            def _sync_find_btn():
                chosen = self._selected_country.get(name)
                find_btn.set_sensitive(not busy and chosen is not None)
                find_btn.set_label(f"Find Exit in {chosen['name']}" if chosen else "Find Working Exit")

            def _render_countries():
                q = search.get_text().strip().lower()
                self._nord_filter[name] = search.get_text()
                while (ch := flow.get_first_child()) is not None:
                    flow.remove(ch)
                if self._countries_cache is None:
                    load_btn = Gtk.Button(label="Load NordVPN Countries")
                    load_btn.connect("clicked", lambda _b: self._load_countries(name))
                    flow.append(load_btn)
                    _sync_find_btn()
                    return
                matches = [
                    c for c in self._countries_cache
                    if not q or q in c["name"].lower() or c["code"].lower().startswith(q)
                ]
                chosen = self._selected_country.get(name)
                for country in matches:
                    btn = Gtk.ToggleButton(label=f"{flag_emoji(country['code'])} {country['code'].upper()}")
                    btn.set_tooltip_text(country["name"])
                    btn.add_css_class("country-chip")
                    btn.set_active(bool(chosen and chosen["code"] == country["code"]))
                    btn.set_sensitive(not busy)
                    btn.connect("clicked", lambda _b, c=country: self._select_country(name, c))
                    flow.append(btn)
                _sync_find_btn()

            find_btn.connect("clicked", lambda _b: self._wg_find_exit(name))
            search.connect("search-changed", lambda _e: _render_countries())
            _render_countries()

            if self._countries_cache is None:
                self._load_countries(name, silent=True)

            picker_card = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            picker_card.add_css_class("boxed-list")
            picker_card.append(picker_box)
            group.add(picker_card)
            return group

        def _build_ssh_group(self, prof: dict, status: dict | None, busy: bool) -> Adw.PreferencesGroup:
            name = prof["name"]
            st = (status or {}).get("state") or "Disconnected"
            host = (status or {}).get("host") or prof.get("sshHost") or ""
            dns = (status or {}).get("dns") or prof.get("sshDns") or "1.1.1.1"
            last_error = (status or {}).get("lastError")
            connected_since = (status or {}).get("connectedSince")
            reconnects = int((status or {}).get("reconnectCount") or 0)

            group = Adw.PreferencesGroup(
                title="SSH Proxy Tunnel",
                description="All TCP and DNS traffic exits through the SSH host; non-DNS UDP is rejected for instant QUIC→TCP fallback.",
            )

            sub_parts = [f"Host: {host or 'Not set'}", f"DNS: {dns}"]
            if st == "Connected" and connected_since:
                sub_parts.append(f"Connected {format_relative_time(connected_since)}")
            elif reconnects > 0 and st == "Reconnecting":
                sub_parts.append(f"Reconnect attempts: {reconnects}")
            status_row = Adw.ActionRow(title=st, subtitle=" · ".join(sub_parts))

            btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
            if busy:
                btn_box.append(Gtk.Spinner(spinning=True))
            if st == "Disconnected":
                conn_btn = Gtk.Button(label="Connect", sensitive=not busy)
                conn_btn.add_css_class("suggested-action")
                conn_btn.connect("clicked", lambda _b: self._ssh_action(name, "connect"))
                btn_box.append(conn_btn)
            else:
                reconn_btn = Gtk.Button(label="Reconnect", sensitive=not busy)
                reconn_btn.connect("clicked", lambda _b: self._ssh_action(name, "reconnect"))
                btn_box.append(reconn_btn)
                disc_btn = Gtk.Button(label="Disconnect", sensitive=not busy)
                disc_btn.connect("clicked", lambda _b: self._ssh_action(name, "disconnect"))
                btn_box.append(disc_btn)
            status_row.add_suffix(btn_box)
            group.add(status_row)

            if st == "HostKeyUnknown":
                key_row = Adw.ActionRow(
                    title="Host Key Not Yet Trusted",
                    subtitle=f"Inspect {host}'s SSH fingerprint before adding it to ~/.ssh/known_hosts.",
                )
                trust_btn = Gtk.Button(label="Inspect & Trust…", valign=Gtk.Align.CENTER, sensitive=not busy)
                trust_btn.add_css_class("suggested-action")
                trust_btn.connect("clicked", lambda _b: self._ssh_inspect_and_trust(name, host))
                key_row.add_suffix(trust_btn)
                group.add(key_row)

            if last_error:
                err_row = Adw.ActionRow(title="Last SSH Error", subtitle=last_error)
                group.add(err_row)

            # Switch host / DNS live without closing apps
            switch_exp = Adw.ExpanderRow(title="Switch SSH Host / DNS", subtitle=f"Current: {host} (DNS {dns})")
            host_entry = Adw.EntryRow(title="SSH Host or Alias")
            host_entry.set_text(host)
            dns_entry = Adw.EntryRow(title="DNS Resolver (IPv4)")
            dns_entry.set_text(dns)
            apply_row = Adw.ActionRow(title="Apply Changes", subtitle="Reconnects tunnel live while keeping sandbox apps open")
            apply_btn = Gtk.Button(label="Switch & Reconnect", valign=Gtk.Align.CENTER, sensitive=not busy)
            apply_btn.add_css_class("suggested-action")

            def _apply_host(_b):
                new_host = host_entry.get_text().strip()
                new_dns = dns_entry.get_text().strip()
                ok_h, msg_h = validate_ssh_host_input(new_host)
                ok_d, msg_d = validate_dns_input(new_dns)
                if not ok_h:
                    self.show_toast(msg_h)
                    return
                if not ok_d:
                    self.show_toast(msg_d)
                    return
                args = [new_host] + ([new_dns] if new_dns else [])
                self._ssh_action(name, "set-host", *args)

            apply_btn.connect("clicked", _apply_host)
            apply_row.add_suffix(apply_btn)
            switch_exp.add_row(host_entry)
            switch_exp.add_row(dns_entry)
            switch_exp.add_row(apply_row)

            ssh_hosts = self._snapshot.get("sshHosts") or []
            if ssh_hosts:
                search = Gtk.SearchEntry(placeholder_text="Filter ~/.ssh/config hosts…", margin_top=6, margin_bottom=6, margin_start=12, margin_end=12)
                hlist = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_bottom=8, margin_start=12, margin_end=12)

                def _render_hosts():
                    q = search.get_text().strip().lower()
                    while (ch := hlist.get_first_child()) is not None:
                        hlist.remove(ch)
                    for item in ssh_hosts:
                        alias = item["alias"]
                        detail = "".join([
                            f"{item['user']}@" if item.get("user") else "",
                            item.get("hostname") or "",
                            f":{item['port']}" if item.get("port") and str(item["port"]) != "22" else "",
                        ])
                        if q and q not in alias.lower() and q not in detail.lower():
                            continue
                        row = Adw.ActionRow(title=alias, subtitle=detail)
                        use_btn = Gtk.Button(label="Use", valign=Gtk.Align.CENTER, sensitive=not busy)
                        use_btn.connect("clicked", lambda _b, a=alias: host_entry.set_text(a))
                        row.add_suffix(use_btn)
                        hlist.append(row)

                search.connect("search-changed", lambda _e: _render_hosts())
                _render_hosts()
                hwrap = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
                hwrap.append(search)
                hwrap.append(hlist)
                switch_exp.add_row(hwrap)

            group.add(switch_exp)
            return group

        def _build_mounts_group(self, prof: dict, busy: bool) -> Adw.PreferencesGroup:
            name = prof["name"]
            share_dl = bool(prof.get("shareDownloads", True))
            dl_path = str(prof.get("downloadsPath") or (Path.home() / "Downloads"))
            raw_mounts = prof.get("mounts") or {}
            mounts = {
                "readOnly": [dict(m) for m in (raw_mounts.get("readOnly") or [])],
                "readWrite": [dict(m) for m in (raw_mounts.get("readWrite") or [])],
            }
            app_ro = prof.get("appReadOnlyMounts") or []
            existing_targets = (
                [m["target"] for m in mounts["readOnly"]]
                + [m["target"] for m in mounts["readWrite"]]
                + [m["target"] for m in app_ro if isinstance(m, dict) and m.get("target")]
            )

            group = Adw.PreferencesGroup(
                title="Shared Folders &amp; Mounts",
                description="Shared with every app in this sandbox. Restart running apps to apply mount changes.",
            )
            add_btn = Gtk.Button(label="+ Add Mount…", valign=Gtk.Align.CENTER, sensitive=not busy)
            add_btn.add_css_class("suggested-action")

            def _open_add(_btn):
                def _on_add(src: str, tgt: str, read_only: bool):
                    updated = {
                        "readOnly": [dict(m) for m in mounts["readOnly"]],
                        "readWrite": [dict(m) for m in mounts["readWrite"]],
                    }
                    updated["readOnly" if read_only else "readWrite"].append({"source": src, "target": tgt})
                    self._update_dynamic_mounts(name, mounts=updated)

                dlg = AddMountDialog(self, existing_targets, _on_add)
                dlg.present(self)

            add_btn.connect("clicked", _open_add)
            group.set_header_suffix(add_btn)

            dl_row = Adw.SwitchRow(
                title="Share ~/Downloads (Read-Write)",
                subtitle=f"Mounts {dl_path} at ~/Downloads by default",
                use_markup=False,
                active=share_dl,
                sensitive=not busy,
            )
            dl_row.connect(
                "notify::active",
                lambda sw, _p: self._update_dynamic_mounts(name, share_downloads=sw.get_active()),
            )
            group.add(dl_row)

            combined = [
                ("readOnly", idx, item) for idx, item in enumerate(mounts["readOnly"])
            ] + [
                ("readWrite", idx, item) for idx, item in enumerate(mounts["readWrite"])
            ]
            if not combined:
                group.add(Adw.ActionRow(
                    title="No custom mounts",
                    subtitle="Use + Add Mount… to share a host file or folder under /mnt",
                    use_markup=False,
                ))
            for key, idx, item in combined:
                is_ro = key == "readOnly"
                row = Adw.ActionRow(title=item["target"], subtitle=item["source"], use_markup=False)
                suffix = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
                suffix.append(make_badge("RO" if is_ro else "RW", "badge-static" if is_ro else "badge-warning"))

                def _switch_mode(_btn, k=key, i=idx):
                    updated = {
                        "readOnly": [dict(m) for m in mounts["readOnly"]],
                        "readWrite": [dict(m) for m in mounts["readWrite"]],
                    }
                    other = "readWrite" if k == "readOnly" else "readOnly"
                    moved = updated[k].pop(i)
                    updated[other].append(moved)
                    self._update_dynamic_mounts(name, mounts=updated)

                def _remove(_btn, k=key, i=idx):
                    updated = {
                        "readOnly": [dict(m) for m in mounts["readOnly"]],
                        "readWrite": [dict(m) for m in mounts["readWrite"]],
                    }
                    updated[k].pop(i)
                    self._update_dynamic_mounts(name, mounts=updated)

                toggle_btn = Gtk.Button(label="Switch to RW" if is_ro else "Switch to RO", sensitive=not busy)
                toggle_btn.connect("clicked", _switch_mode)
                suffix.append(toggle_btn)

                del_btn = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text="Remove mount", sensitive=not busy)
                del_btn.add_css_class("flat")
                del_btn.connect("clicked", _remove)
                suffix.append(del_btn)

                row.add_suffix(suffix)
                group.add(row)

            for item in app_ro:
                row = Adw.ActionRow(
                    title=item["target"],
                    subtitle=f"{item['source']} ({item.get('app', 'App')} built-in)",
                    use_markup=False,
                )
                suffix = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
                suffix.append(make_badge("RO", "badge-static"))
                suffix.append(make_badge("App", "badge-static"))
                row.add_suffix(suffix)
                group.add(row)
            return group

        def _build_declarative_mounts_group(self, prof: dict) -> Adw.PreferencesGroup:
            name = prof["name"]
            share_dl = bool(prof.get("shareDownloads", True))
            dl_path = str(prof.get("downloadsPath") or (Path.home() / "Downloads"))
            raw_mounts = prof.get("mounts") or {}
            ro_mounts = raw_mounts.get("readOnly") or []
            rw_mounts = raw_mounts.get("readWrite") or []

            group = Adw.PreferencesGroup(
                title="Shared Folders &amp; Mounts",
                description=f"Configured declaratively in NixOS (smind.nslaunch.profiles.{name}).",
            )
            dl_row = Adw.ActionRow(
                title="~/Downloads (default)",
                subtitle=f"{dl_path} → ~/Downloads" if share_dl else "Disabled (shareDownloads = false)",
                use_markup=False,
            )
            dl_suffix = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
            dl_suffix.append(make_badge("RW" if share_dl else "OFF", "badge-warning" if share_dl else "badge-static"))
            dl_suffix.append(make_badge("Static", "badge-static"))
            dl_row.add_suffix(dl_suffix)
            group.add(dl_row)

            for item in ro_mounts:
                row = Adw.ActionRow(title=item["target"], subtitle=item["source"], use_markup=False)
                suffix = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
                suffix.append(make_badge("RO", "badge-static"))
                suffix.append(make_badge("Static", "badge-static"))
                row.add_suffix(suffix)
                group.add(row)
            for item in rw_mounts:
                row = Adw.ActionRow(title=item["target"], subtitle=item["source"], use_markup=False)
                suffix = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
                suffix.append(make_badge("RW", "badge-warning"))
                suffix.append(make_badge("Static", "badge-static"))
                row.add_suffix(suffix)
                group.add(row)
            return group

        def _build_dynamic_config_group(self, prof: dict, busy: bool) -> Adw.PreferencesGroup:
            name = prof["name"]
            catalog = self._snapshot.get("catalog") or {}
            palette = catalog.get("palette") or DEFAULT_PALETTE
            app_cfg = dict(prof.get("appConfig") or {})

            group = Adw.PreferencesGroup(
                title="Configuration",
                description="Changes to dynamic sandboxes are saved in your XDG config and update desktop launchers immediately.",
            )

            color_row = Adw.ActionRow(title="Tray Colour", subtitle="Badge background behind panel icons")
            strip = ColorPickerStrip(palette, prof.get("trayColor"), lambda c: self._update_dynamic_color(name, c))
            strip.set_sensitive(not busy)
            color_row.add_suffix(strip)
            group.add(color_row)

            live_cfg = {
                k: {
                    "enabled": bool(v.get("enabled", False)),
                    "permissions": dict(v.get("permissions") or {}),
                    "autostart": bool(v.get("autostart", False)),
                    "startHidden": bool(v.get("startHidden", False)),
                }
                for k, v in (prof.get("appConfig") or {}).items()
            }
            for cat_app in catalog.get("apps") or []:
                app_id = cat_app["id"]
                defaults = cat_app.get("defaultPermissions") or {}
                cur = live_cfg.get(app_id) or {
                    "enabled": False,
                    "permissions": dict(defaults),
                    "autostart": False,
                    "startHidden": False,
                }
                perms = cur.get("permissions") or defaults
                cur_autostart = bool(cur.get("autostart", False))
                cur_hidden = bool(cur.get("startHidden", False))

                exp = Adw.ExpanderRow(title=cat_app["name"], use_markup=False)
                exp.add_prefix(make_app_image(cat_app.get("icon", ""), pixel_size=24))
                en_sw = Gtk.Switch(valign=Gtk.Align.CENTER, active=bool(cur.get("enabled", False)), sensitive=not busy)
                exp.add_suffix(en_sw)

                audio_row = Adw.SwitchRow(title="Audio (PulseAudio & mic)", use_markup=False, active=bool(perms.get("audio", False)), sensitive=not busy)
                camera_row = Adw.SwitchRow(title="Camera (V4L2 webcams)", use_markup=False, active=bool(perms.get("camera", False)), sensitive=not busy)
                autostart_row = Adw.SwitchRow(
                    title="Autostart on login",
                    subtitle="Launch automatically when your desktop session starts",
                    use_markup=False,
                    active=cur_autostart,
                    sensitive=not busy,
                )
                hidden_row = Adw.SwitchRow(
                    title="Start hidden",
                    subtitle="Minimize initial window to the top panel icon on autostart",
                    use_markup=False,
                    active=cur_hidden,
                    sensitive=(not busy) and cur_autostart,
                )

                def _save_app(_widget=None, _pspec=None, aid=app_id, esw=en_sw, arow=audio_row,
                              crow=camera_row, autosw=autostart_row, hrow=hidden_row):
                    hrow.set_sensitive((not busy) and autosw.get_active())
                    live_cfg[aid] = {
                        "enabled": esw.get_active(),
                        "permissions": {
                            "audio": arow.get_active(),
                            "camera": crow.get_active(),
                        },
                        "autostart": autosw.get_active(),
                        "startHidden": hrow.get_active(),
                    }
                    self._update_dynamic_apps(name, {k: dict(v) for k, v in live_cfg.items()})

                en_sw.connect("notify::active", _save_app)
                audio_row.connect("notify::active", _save_app)
                camera_row.connect("notify::active", _save_app)
                autostart_row.connect("notify::active", _save_app)
                hidden_row.connect("notify::active", _save_app)

                exp.add_row(audio_row)
                exp.add_row(camera_row)
                exp.add_row(autostart_row)
                exp.add_row(hidden_row)
                group.add(exp)
            return group

        def _build_danger_group(self, prof: dict, busy: bool) -> Adw.PreferencesGroup:
            name = prof["name"]
            group = Adw.PreferencesGroup(title="Danger Zone")
            row = Adw.ActionRow(
                title="Destroy Sandbox",
                subtitle="Stops running apps, removes VPN namespace and desktop launchers" +
                         (" (logs out Tailscale node)" if prof.get("tailscale") else ""),
            )
            btn = Gtk.Button(label="Destroy…", valign=Gtk.Align.CENTER, sensitive=not busy)
            btn.add_css_class("destructive-action")
            btn.connect("clicked", lambda _b: self._confirm_destroy(prof))
            row.add_suffix(btn)
            group.add(row)
            return group

        def _confirm_destroy(self, prof: dict) -> None:
            name = prof["name"]
            dialog = Adw.AlertDialog(
                heading=f"Destroy sandbox '{name}'?",
                body="Running apps in this sandbox will be terminated and its network namespace and VPN tunnel will be removed.",
            )
            delete_check = Gtk.CheckButton(
                label=f"Also permanently delete sandbox home data (~/.local/share/nslaunch/profiles/{name})"
            )
            dialog.set_extra_child(delete_check)
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("destroy", "Destroy")
            dialog.set_response_appearance("destroy", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_default_response("cancel")
            dialog.set_close_response("cancel")

            def _on_response(_dlg, response: str):
                if response == "destroy":
                    self._destroy_sandbox(name, delete_check.get_active())

            dialog.connect("response", _on_response)
            dialog.present(self)

        def _copy_text(self, value: str) -> None:
            clipboard = Gdk.Display.get_default().get_clipboard()
            clipboard.set(value)
            self.show_toast("Copied to clipboard")

        def _launch_app(self, target: dict) -> None:
            try:
                self.client.launch_app(target["backend"], target["profile"], target["appId"])
                self.show_toast(f"Launching {target['app']} in {target['profile']}…")
                GLib.timeout_add_seconds(1, lambda: (self.trigger_refresh(), GLib.SOURCE_REMOVE)[1])
            except Exception as error:
                self.show_toast(f"Could not launch {target['app']}: {error}")

        def _stop_app(self, target: dict) -> None:
            def _worker():
                try:
                    self.client.stop_app(target["profile"], target["backend"], target["appId"])
                    GLib.idle_add(self._after_simple_action, f"Stopped {target['app']} in {target['profile']}")
                except Exception as error:
                    GLib.idle_add(self.show_toast, str(error))

            threading.Thread(target=_worker, daemon=True).start()

        def _after_simple_action(self, msg: str) -> bool:
            self.show_toast(msg)
            self.trigger_refresh(force_detail=True)
            return GLib.SOURCE_REMOVE

        def _ts_action(self, profile: str, op: str, arg: str | None = None) -> None:
            self._busy_profiles.add(profile)
            self._render_detail(force=True)

            def _worker():
                try:
                    res = self.client.ts_action(profile, op, arg)
                    GLib.idle_add(self._on_ts_done, profile, op, res, None)
                except Exception as error:
                    GLib.idle_add(self._on_ts_done, profile, op, None, str(error))

            threading.Thread(target=_worker, daemon=True).start()

        def _ts_login(self, profile: str) -> None:
            self._busy_profiles.add(profile)
            self._render_detail(force=True)

            def _worker():
                try:
                    res = self.client.ts_action(profile, "login")
                    GLib.idle_add(self._on_ts_done, profile, "login", res, None)
                except Exception as error:
                    GLib.idle_add(self._on_ts_done, profile, "login", None, str(error))

            threading.Thread(target=_worker, daemon=True).start()

        def _on_ts_done(self, profile: str, op: str, res: dict | None, error: str | None) -> bool:
            self._busy_profiles.discard(profile)
            if error:
                self.show_toast(error)
            else:
                if res and res.get("status"):
                    self._snapshot.setdefault("tsStatus", {})[profile] = res["status"]
                if op == "login":
                    url = (res or {}).get("authUrl")
                    if url:
                        self._ts_auth_urls[profile] = url
                        self.show_toast("Tailscale sign-in link ready")
                    else:
                        self.show_toast("Tailscale is already connected or awaiting auth")
                else:
                    self.show_toast(f"Tailscale {op} completed for {profile}")
            self._render_sidebar()
            self._render_detail(force=True)
            self.trigger_refresh()
            return GLib.SOURCE_REMOVE

        def _load_countries(self, profile: str, *, silent: bool = False) -> None:
            def _worker():
                try:
                    countries = self.client.wg_countries(profile)
                    GLib.idle_add(self._on_countries_loaded, countries, None, silent)
                except Exception as error:
                    GLib.idle_add(self._on_countries_loaded, None, str(error), silent)

            threading.Thread(target=_worker, daemon=True).start()

        def _on_countries_loaded(self, countries: list[dict] | None, error: str | None, silent: bool) -> bool:
            if error:
                if not silent:
                    self.show_toast(error)
            elif countries is not None:
                self._countries_cache = countries
                self._render_detail(force=True)
            return GLib.SOURCE_REMOVE

        def _select_country(self, profile: str, country: dict) -> None:
            self._selected_country[profile] = country
            self._status_messages.pop(profile, None)
            self._render_detail(force=True)

        def _wg_find_exit(self, profile: str) -> None:
            country = self._selected_country.get(profile)
            if not country or profile in self._busy_profiles:
                return
            self._busy_profiles.add(profile)
            self._status_messages[profile] = f"Searching for a verified working exit in {country['name']}…"
            self._render_detail(force=True)

            def _worker():
                try:
                    res = self.client.wg_find_exit(profile, country["code"])
                    GLib.idle_add(self._on_wg_done, profile, res, None)
                except Exception as error:
                    GLib.idle_add(self._on_wg_done, profile, None, str(error))

            threading.Thread(target=_worker, daemon=True).start()

        def _wg_reset_exit(self, profile: str) -> None:
            if profile in self._busy_profiles:
                return
            self._busy_profiles.add(profile)
            self._render_detail(force=True)

            def _worker():
                try:
                    res = self.client.wg_reset_exit(profile)
                    GLib.idle_add(self._on_wg_done, profile, res, None)
                except Exception as error:
                    GLib.idle_add(self._on_wg_done, profile, None, str(error))

            threading.Thread(target=_worker, daemon=True).start()

        def _on_wg_done(self, profile: str, res: dict | None, error: str | None) -> bool:
            self._busy_profiles.discard(profile)
            if error:
                self._status_messages[profile] = error
                self.show_toast(error)
            else:
                if res and res.get("status"):
                    self._snapshot.setdefault("wgStatus", {})[profile] = res["status"]
                msg = (res or {}).get("message") or "WireGuard exit updated"
                self._status_messages[profile] = msg
                self.show_toast(msg)
            self._render_sidebar()
            self._render_detail(force=True)
            self.trigger_refresh()
            return GLib.SOURCE_REMOVE

        def _ssh_action(self, profile: str, op: str, *extra: str) -> None:
            self._busy_profiles.add(profile)
            self._render_detail(force=True)

            def _worker():
                try:
                    res = self.client.ssh_action(profile, op, *extra)
                    GLib.idle_add(self._on_ssh_done, profile, op, res, None)
                except Exception as error:
                    GLib.idle_add(self._on_ssh_done, profile, op, None, str(error))

            threading.Thread(target=_worker, daemon=True).start()

        def _on_ssh_done(self, profile: str, op: str, res: dict | None, error: str | None) -> bool:
            self._busy_profiles.discard(profile)
            if error:
                self.show_toast(error)
            else:
                if res and res.get("status"):
                    self._snapshot.setdefault("sshStatus", {})[profile] = res["status"]
                self.show_toast(f"SSH {op} completed for '{profile}'")
            self._render_sidebar()
            self._render_detail(force=True)
            self.trigger_refresh()
            return GLib.SOURCE_REMOVE

        def _ssh_inspect_and_trust(self, profile: str, host: str) -> None:
            self._busy_profiles.add(profile)
            self._render_detail(force=True)

            def _worker():
                try:
                    info = self.client.ssh_action(profile, "inspect-host-key", host)
                    GLib.idle_add(self._show_trust_host_dialog, profile, host, info, None)
                except Exception as error:
                    GLib.idle_add(self._show_trust_host_dialog, profile, host, None, str(error))

            threading.Thread(target=_worker, daemon=True).start()

        def _show_trust_host_dialog(self, profile: str, host: str, info: dict | None, error: str | None) -> bool:
            self._busy_profiles.discard(profile)
            self._render_detail(force=True)
            if error or not info:
                self.show_toast(error or "Could not inspect SSH host key")
                return GLib.SOURCE_REMOVE
            fps = "\n".join(info.get("fingerprints") or [])
            dialog = Adw.AlertDialog(
                heading=f"Trust SSH host key for {info.get('hostname')}:{info.get('port')}?",
                body=f"Verify these fingerprints before adding to ~/.ssh/known_hosts:\n\n{fps}",
            )
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("trust", "Trust & Connect")
            dialog.set_response_appearance("trust", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response("cancel")
            dialog.set_close_response("cancel")

            def _on_response(_dlg, response: str):
                if response == "trust":
                    self._ssh_action(profile, "trust-host-key", host)

            dialog.connect("response", _on_response)
            dialog.present(self)
            return GLib.SOURCE_REMOVE

        def _update_dynamic_color(self, profile: str, color: str) -> None:
            def _worker():
                try:
                    self.client.update_sandbox(profile, color=color)
                    GLib.idle_add(self._after_simple_action, f"Updated colour for '{profile}'")
                except Exception as error:
                    GLib.idle_add(self.show_toast, str(error))

            threading.Thread(target=_worker, daemon=True).start()

        def _update_dynamic_apps(self, profile: str, apps_cfg: dict) -> None:
            def _worker():
                try:
                    self.client.update_sandbox(profile, apps_cfg=apps_cfg)
                    GLib.idle_add(self._after_simple_action, f"Updated apps for '{profile}'")
                except Exception as error:
                    GLib.idle_add(self._after_simple_action, str(error))

            threading.Thread(target=_worker, daemon=True).start()

        def _update_dynamic_mounts(self, profile: str, *, share_downloads: bool | None = None,
                                   mounts: dict | None = None) -> None:
            def _worker():
                try:
                    self.client.update_sandbox(profile, share_downloads=share_downloads, mounts=mounts)
                    GLib.idle_add(self._after_simple_action, f"Updated mounts for '{profile}' (restart running apps to apply)")
                except Exception as error:
                    GLib.idle_add(self._after_simple_action, str(error))

            threading.Thread(target=_worker, daemon=True).start()

        def _destroy_sandbox(self, profile: str, delete_data: bool) -> None:
            self._busy_profiles.add(profile)
            self._render_detail(force=True)

            def _worker():
                try:
                    self.client.destroy_sandbox(profile, delete_data)
                    GLib.idle_add(self._on_destroyed, profile, None)
                except Exception as error:
                    GLib.idle_add(self._on_destroyed, profile, str(error))

            threading.Thread(target=_worker, daemon=True).start()

        def _on_destroyed(self, profile: str, error: str | None) -> bool:
            self._busy_profiles.discard(profile)
            if error:
                self.show_toast(error)
                self._render_detail(force=True)
                return GLib.SOURCE_REMOVE
            self.show_toast(f"Destroyed sandbox '{profile}'")
            if self._selected_name == profile:
                self._selected_name = None
            self.trigger_refresh(force_detail=True)
            return GLib.SOURCE_REMOVE

    class SandboxManagerApp(Adw.Application):
        def __init__(self):
            super().__init__(
                application_id="io.smind.nslaunch.Manager",
                flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE,
            )
            self.window: ManagerWindow | None = None
            self._resident = False
            self.add_main_option("sandbox", ord("s"), GLib.OptionFlags.NONE, GLib.OptionArg.STRING, "Select sandbox", "NAME")
            self.add_main_option("new", ord("n"), GLib.OptionFlags.NONE, GLib.OptionArg.NONE, "Open New Sandbox dialog", None)
            self.add_main_option("hidden", 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE, "Start hidden in background", None)
            self.add_main_option("quit", ord("q"), GLib.OptionFlags.NONE, GLib.OptionArg.NONE, "Quit running instance", None)

        def do_startup(self):
            Adw.Application.do_startup(self)
            provider = Gtk.CssProvider()
            provider.load_from_string(APP_CSS)
            display = Gdk.Display.get_default()
            if display is not None:
                Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        def _ensure_window(self) -> ManagerWindow:
            if self.window is None:
                maint_bin = os.environ.get("NSLAUNCH_MAINT_BIN", "nsmaint")
                launch_bin = os.environ.get("NSLAUNCH_BIN", "nslaunch")
                self.window = ManagerWindow(self, BackendClient(maint_bin, launch_bin))
                self.window.connect("destroy", lambda _w: setattr(self, "window", None))
            return self.window

        def do_activate(self):
            win = self._ensure_window()
            if self._resident:
                win.set_hide_on_close(True)
            win.resume_polling()
            win.present()

        def do_command_line(self, command_line):
            opts = command_line.get_options_dict().end().unpack()
            if opts.get("quit"):
                if self._resident:
                    self._resident = False
                    self.release()
                self.quit()
                return 0
            if opts.get("hidden"):
                if not self._resident:
                    self._resident = True
                    self.hold()
                win = self._ensure_window()
                win.set_hide_on_close(True)
                win.pause_polling()
                return 0
            win = self._ensure_window()
            if self._resident:
                win.set_hide_on_close(True)
            if isinstance(opts.get("sandbox"), str) and opts["sandbox"]:
                win.select_sandbox(opts["sandbox"])
            win.resume_polling()
            win.present()
            if opts.get("new"):
                win.request_create_dialog()
            return 0

    app = SandboxManagerApp()
    return app.run(argv)


if __name__ == "__main__":
    sys.exit(run_gui(sys.argv))
