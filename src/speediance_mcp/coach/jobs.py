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
from ..tools._template_identity import positive_id
from ..tools.calendar import reservation_flag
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


def _completed(row: JsonObject, *, from_history: bool = False) -> bool:
    if positive_id(row.get("trainingId")) is None or reservation_flag(row.get("belongUserHealth", False)):
        return False
    if "isFinish" in row:
        return reservation_flag(row["isFinish"])
    # The history feed normally contains completed sessions with no explicit finish flag.
    return from_history and not reservation_flag(row.get("isReservation", False))


def run(app: App, settings: Jobs, role: str, *args: str) -> str:
    if role == "status":
        day_text, = args
        day = date.fromisoformat(parse_date(day_text))
        zone = ZoneInfo(settings.timezone)
        for entry in app.api.calendar(day.strftime("%Y-%m"), require_list=True):
            if entry.get("date") == day.isoformat() and any(
                isinstance(plan, dict) and _completed(plan) for plan in entry.get("trainingPlanList") or []
            ):
                return "yes"
        # Use the same buffered date range and local timestamps as the follow-up job.
        history = followup._history(app.api, day, day, zone)
        return "yes" if any(_completed(row, from_history=True) for _, row in history) else "no"
    if role not in ("followup", "watch") or args:
        raise ValueError("Unknown job.")
    messages = []
    failed = False
    today = datetime.now(ZoneInfo(settings.timezone)).date()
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
                        messages.append(followup.run(app, today, settings, state, persist))
            except Exception as exc:
                print("followup", type(exc).__name__, file=sys.stderr)
                failed = True
        path = settings.state / "seen.json"
        try:
            previous = json.loads(path.read_bytes()) if path.exists() else None
            updated, message = watch.review(app, today, settings, previous)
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
