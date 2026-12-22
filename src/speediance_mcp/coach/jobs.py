"""Run one fixed job, with a durable journal shared by the local scheduler calls."""
from __future__ import annotations

import fcntl
import json
import logging
import os
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ..models import JsonObject
from ..tools._common import parse_date
from ..tools.calendar import completed_session
from ..tools.context import App
from . import followup, watch
from .settings import Jobs


def save(path: Path, state: JsonObject) -> None:
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(state, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _status(app: App, day: date, zone: ZoneInfo, now: datetime) -> str:
    uncertain = False

    def confirmed(row: JsonObject, *, history: bool = False) -> bool:
        nonlocal uncertain
        if not completed_session(row, from_history=history):
            return False
        try:
            start, _ = followup.session_times(row, zone, now)
            if not start or start.date() == day:
                return True
        except (ValueError, OverflowError):
            pass
        uncertain = True
        return False

    for entry in app.api.calendar(day.strftime("%Y-%m"), require_list=True):
        if entry.get("date") != day.isoformat():
            continue
        plans = entry.get("trainingPlanList")
        if not isinstance(plans, list) or not all(isinstance(p, dict) for p in plans):
            uncertain = True
        elif any(confirmed(p) for p in plans):
            return "yes"
    try:
        for _, row in followup._history(app.api, day, day, zone):
            if confirmed(row, history=True):
                return "yes"
    except (ValueError, OverflowError):
        return "unknown"
    return "unknown" if uncertain else "no"


def run(app: App, settings: Jobs, role: str, *args: str) -> str:
    zone = ZoneInfo(settings.timezone)
    now = datetime.now(zone)
    if role == "status":
        day_text, = args
        return _status(app, date.fromisoformat(parse_date(day_text)), zone, now)
    if role not in ("followup", "watch") or args:
        raise ValueError("Unknown job.")
    messages = []
    failed = False
    with (settings.state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if role == "followup":
            journal = settings.state / "followup.json"
            try:
                try:
                    state = json.loads(journal.read_bytes())
                except FileNotFoundError:
                    state = {}
                else:
                    if (not isinstance(state, dict) or state.get("status") not in (
                            "creating", "created", "booking", "booked", "occupied", "review")
                            or "day" not in state
                            or any(date.fromisoformat(state[key]).isoformat() != state[key]
                                   for key in ("day", "target", "write_through") if key in state)):
                        raise ValueError("Invalid progress journal.")
                def persist(entry: JsonObject) -> None:
                    save(journal, entry)

                if followup.write_blocked(state, persist):
                    messages.append(settings.messages.interrupted)
                else:
                    app.api.profile()
                    with app.api.client.pin_template_scope():
                        messages.append(followup.run(app, now, settings, state, persist))
            except Exception as exc:
                print("followup", type(exc).__name__, file=sys.stderr)
                failed = True
        path = settings.state / "seen.json"
        try:
            previous = json.loads(path.read_bytes()) if path.exists() else None
            updated, message = watch.review(app, now, settings, previous)
            if updated != previous:
                save(path, updated)
            messages.append(message)
        except Exception as exc:
            print("watch", type(exc).__name__, file=sys.stderr)
            failed = True
    if failed and not any(messages):
        raise RuntimeError("Job incomplete.")
    return "\n".join(filter(None, messages))


def main(config: str, role: str, *args: str) -> int:
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    app = App(coach=True)
    try:
        result = run(app, Jobs.model_validate_json(Path(config).read_bytes()), role, *args)
        if result:
            print(result)
        return 0
    except Exception as exc:
        print("job", type(exc).__name__, file=sys.stderr)
        if role == "status":
            print("unknown")
            return 0
        return 1
    finally:
        app.close()


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
