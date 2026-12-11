#!/usr/bin/env python3
import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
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
def running_app(runtime: Path, pid: int, profile: str, backend: str, app_id: str, app: str):
    identity = process(pid)
    if identity is None:
        yield
        return
    records = runtime / "running"
    records.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=records) as temporary:
        json.dump({"pid": pid, "start": identity.start, "profile": profile, "backend": backend,
                   "appId": app_id, "app": app}, temporary)
        temporary.flush()
        marker = records / f"{pid}-{identity.start}.json"
        marker.hardlink_to(temporary.name)
        try:
            yield
        finally:
            marker.unlink(missing_ok=True)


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
            apps.append(ActiveApp(pid, identity.start, profile, backend, app, app_id))
        except (OSError, TypeError, KeyError, ValueError):
            continue
    return apps


def running(runtime: Path) -> list[dict]:
    identities = {(app.profile, app.backend, app.app) for app in active_apps(runtime)}
    return [dict(profile=profile, backend=backend, app=app) for profile, backend, app in sorted(identities)]


def restorable(runtime: Path, targets: dict[str, dict[str, str]], pids: list[int]) -> list[dict]:
    by_pid = {app.pid: app for app in active_apps(runtime)}
    result = []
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
                if app.app_id is not None and (icon := targets.get(app.profile, {}).get(app.app_id)):
                    result.append(dict(pid=window_pid, profile=app.profile, backend=app.backend,
                                       appId=app.app_id, app=app.app, icon=icon))
                break
            pid = identity.parent
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect active application sandboxes for this desktop runtime")
    commands = parser.add_subparsers(dest="command", required=True)
    inventory = commands.add_parser("running")
    inventory.add_argument("runtime", type=Path)
    restore = commands.add_parser("restorable")
    restore.add_argument("runtime", type=Path)
    restore.add_argument("configured_apps", type=Path)
    restore.add_argument("pid", type=int, nargs="+")
    args = parser.parse_args()
    if args.command == "running":
        result = running(args.runtime)
    else:
        result = restorable(args.runtime, json.loads(args.configured_apps.read_text()), args.pid)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
