#!/usr/bin/env python3
import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import tempfile


def start_time(pid: int) -> str | None:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except (OSError, UnicodeError):
        return None
    if fields[0] == "Z":
        return None
    return fields[19]


@contextmanager
def running_app(runtime: Path, pid: int, profile: str, backend: str, app: str):
    start = start_time(pid)
    if start is None:
        yield
        return
    records = runtime / "running"
    records.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=records) as temporary:
        json.dump({"pid": pid, "start": start, "profile": profile, "backend": backend, "app": app}, temporary)
        temporary.flush()
        marker = records / f"{pid}-{start}.json"
        marker.hardlink_to(temporary.name)
        try:
            yield
        finally:
            marker.unlink(missing_ok=True)


def running(runtime: Path) -> list[dict]:
    active = []
    for marker in (runtime / "running").glob("*.json"):
        try:
            record = json.loads(marker.read_text())
            pid = record["pid"]
            if not isinstance(pid, int) or pid <= 0 or start_time(pid) != record["start"]:
                continue
            if marker.name != f"{pid}-{record['start']}.json":
                continue
            record = {key: record[key] for key in ("profile", "backend", "app")}
            if all(isinstance(value, str) for value in record.values()) and record not in active:
                active.append(record)
        except (OSError, TypeError, KeyError, ValueError):
            continue
    return sorted(active, key=lambda record: (record["profile"], record["backend"], record["app"]))


def main() -> None:
    parser = argparse.ArgumentParser(description="List active application sandboxes for this desktop runtime")
    parser.add_argument("runtime", type=Path)
    print(json.dumps(running(parser.parse_args().runtime)))


if __name__ == "__main__":
    main()
