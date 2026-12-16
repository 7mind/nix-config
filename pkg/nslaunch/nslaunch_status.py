#!/usr/bin/env python3
import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
import tempfile


@dataclass(frozen=True)
class Process:
    parent: int
    start: str


@dataclass(frozen=True)
class ActiveApp:
    pid: int
    start: str
    profile: str
    backend: str
    app: str
    app_id: str | None
    start_hidden: bool = False


def process(pid: int) -> Process | None:
    if pid <= 0:
        return None
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        if fields[0] != "Z":
            return Process(int(fields[1]), fields[19])
    except (OSError, UnicodeError, IndexError, ValueError):
        pass
    return None


@contextmanager
def running_app(runtime: Path, pid: int, profile: str, backend: str, app_id: str, app: str,
                *, start_hidden: bool = False):
    identity = process(pid)
    if identity is None:
        yield
        return
    records = runtime / "running"
    records.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=records) as temporary:
        payload = {"pid": pid, "start": identity.start, "profile": profile, "backend": backend,
                   "appId": app_id, "app": app}
        if start_hidden:
            payload["startHidden"] = True
        json.dump(payload, temporary)
        temporary.flush()
        marker = records / f"{pid}-{identity.start}.json"
        marker.hardlink_to(temporary.name)
        try:
            yield
        finally:
            marker.unlink(missing_ok=True)


def track(runtime: Path, profile: str, backend: str, app_id: str, app: str, command: list[str],
          *, start_hidden: bool = False) -> int:
    runtime.mkdir(mode=0o700, exist_ok=True)
    child = subprocess.Popen(command)
    try:
        with running_app(runtime, child.pid, profile, backend, app_id, app, start_hidden=start_hidden):
            status = child.wait()
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait()
    return status if status >= 0 else 128 - status


def active_apps(runtime: Path) -> list[ActiveApp]:
    apps = []
    for marker in (runtime / "running").glob("*.json"):
        try:
            record = json.loads(marker.read_text())
            pid = record["pid"]
            identity = process(pid) if type(pid) is int else None
            if identity is None or identity.start != record["start"]:
                continue
            if marker.name != f"{pid}-{identity.start}.json":
                continue
            profile, backend, app = (record[key] for key in ("profile", "backend", "app"))
            app_id = record.get("appId")
            if not all(isinstance(value, str) for value in (profile, backend, app)):
                continue
            if app_id is not None and not isinstance(app_id, str):
                continue
            apps.append(ActiveApp(pid, identity.start, profile, backend, app, app_id,
                                  bool(record.get("startHidden", False))))
        except (OSError, TypeError, KeyError, ValueError):
            continue
    return apps


def running(runtime: Path) -> list[dict]:
    identities = {(app.profile, app.backend, app.app) for app in active_apps(runtime)}
    return [dict(profile=profile, backend=backend, app=app) for profile, backend, app in sorted(identities)]


def restore_state(runtime: Path, targets: dict[str, dict[str, dict]], pids: list[int]) -> dict:
    by_pid = {app.pid: app for app in active_apps(runtime)}
    running = {}
    for app in by_pid.values():
        if app.app_id is not None and (target := targets.get(app.profile, {}).get(app.app_id)):
            entry = dict(profile=app.profile, backend=app.backend, appId=app.app_id,
                         app=target["app"], icon=target["icon"], reopenHidden=target["reopenHidden"],
                         panelIcon=target["panelIcon"], showWhileVisible=target["showWhileVisible"],
                         trayColor=target["trayColor"],
                         source=target.get("source", "declarative"),
                         instance=f"{app.pid}:{app.start}",
                         startHidden=app.start_hidden)
            if "permissions" in target:
                entry["permissions"] = target["permissions"]
            running[app.pid] = entry
    windows = []
    for window_pid in pids:
        pid = window_pid
        seen = set()
        while pid > 0 and pid not in seen:
            seen.add(pid)
            identity = process(pid)
            if identity is None:
                break
            app = by_pid.get(pid)
            if app is not None and app.start == identity.start:
                if pid in running:
                    windows.append(dict(pid=window_pid, **running[pid]))
                break
            pid = identity.parent
    return {"running": list(running.values()), "windows": windows}


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect active application sandboxes for this desktop runtime")
    commands = parser.add_subparsers(dest="command", required=True)
    inventory = commands.add_parser("running")
    inventory.add_argument("runtime", type=Path)
    tracked = commands.add_parser("track")
    tracked.add_argument("--start-hidden", action="store_true")
    tracked.add_argument("runtime", type=Path)
    for field in ("profile", "backend", "app_id", "app"):
        tracked.add_argument(field)
    tracked.add_argument("argv", nargs="+")
    for command in ("restorable", "restore-state"):
        restore = commands.add_parser(command)
        restore.add_argument("runtime", type=Path)
        restore.add_argument("configured_apps", type=Path)
        restore.add_argument("pid", type=int, nargs="+" if command == "restorable" else "*")
    args = parser.parse_args()
    if args.command == "track":
        try:
            raise SystemExit(track(args.runtime, args.profile, args.backend, args.app_id, args.app,
                                   args.argv, start_hidden=args.start_hidden))
        except OSError as error:
            parser.exit(1, f"nslaunch: {error}\n")
        except KeyboardInterrupt:
            raise SystemExit(130)
    if args.command == "running":
        result = running(args.runtime)
    else:
        raw_targets = json.loads(args.configured_apps.read_text())
        if isinstance(raw_targets, dict) and "restoreApps" in raw_targets:
            import nslaunch_state
            targets = nslaunch_state.build_restore_targets(raw_targets)
        else:
            targets = raw_targets
        state = restore_state(args.runtime, targets, args.pid)
        if args.command == "restorable":
            result = [{k: window[k] for k in ("pid", "profile", "backend", "appId", "app", "icon")}
                      for window in state["windows"] if window["panelIcon"]]
        else:
            result = state
    print(json.dumps(result))


if __name__ == "__main__":
    main()
