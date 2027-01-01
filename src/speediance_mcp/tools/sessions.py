from __future__ import annotations

import datetime as dt
import math
from decimal import Decimal, InvalidOperation
from typing import Annotated, TypedDict

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from ..library import exercise_group_id as positive_id
from ..models import Exercise, JsonObject
from ..speediance import offmachine as offmachine_adapt
from ..speediance.api import PLAN_CALENDAR_TYPES, SessionNotFound
from ..speediance.client import SpeedianceError
from ..speediance.course_report import is_program
from ..speediance.parsing import (
    derive_cardio_stats,
    downsample,
    find_uuid,
    heart_rate_values,
    intervals_from,
    is_cardio,
    nonnegative,
    rowing_telemetry,
    session_uuid,
)
from ..speediance.routes import FREE_ROUTE, MANUAL_TYPE
from ..speediance.writes import MODE_NAMES
from ._common import is_health_import, other_activity, parse_date, parse_month, session_exercises
from .context import App

ROWING_GAP_NOTE = ("No per-interval detail for this session: it has no rowing telemetry and isn't a "
                   "guided cardio session, so only the totals above are available.")
HR_POINTS = 600
WRITEBACK_SLACK = dt.timedelta(minutes=2)
MODE_HINT_NOTE = ("modeHint comes from the source template's likely post-session write-back, not "
                  "from the session telemetry. The overload amount is not recorded.")


def _calendar_open_with(entry: JsonObject) -> JsonObject | None:
    if entry.get("isFinish") == 1 and entry.get("trainingId"):
        return {"tool": "get_session_detail", "training_id": entry["trainingId"]}
    course_id = entry.get("courseId")
    if type(course_id) is int and course_id > 0:
        target = {"tool": "get_planned_session", "course_id": course_id}
        kind = entry.get("type")
        if type(kind) is int and kind in PLAN_CALENDAR_TYPES:
            target["type"] = kind
        return target
    if not course_id and entry.get("templateId") and entry.get("code"):
        return {"tool": "get_workout", "code": entry["code"]}
    return None


def get_calendar(app: App, month: str) -> JsonObject:
    """What's scheduled and trained in a month (`month` = 'YYYY-MM'). Each day carries its
    trainingPlanList. The raw calendar feed hides completed custom-template sessions, so completed
    sessions from the history feed are merged in with source:"history"; pass their trainingId to
    get_session_detail. `openWith` gives the tool and arguments for recognized entries. Reservations
    (isReservation:true) may be custom templates or official courses; a courseReservationId identifies a
    course booking, whose `code` is its course_code, not a template code. Activity imported
    from the user's phone health app (walks, rides, other off-machine work that reached Speediance)
    is listed per day under otherActivities — count it in weekly load, but it isn't a gym session.
    Speediance only holds what the phone synced; other sources (e.g. a wellness app) may have more."""
    month, first, last = parse_month(month)
    days = [d for d in app.api.calendar(month) if isinstance(d, dict) and d.get("date")]
    by_date = {d["date"]: d for d in days}
    for record in app.api.history(first, last):
        date = str(record.get("startTime", ""))[:10]
        if is_health_import(record):
            if date:
                day = by_date.setdefault(date, {"date": date, "trainingPlanList": []})
                day.setdefault("otherActivities", []).append(other_activity(record))
            continue
        day = by_date.setdefault(date, {"date": date, "trainingPlanList": []})
        plans = day.setdefault("trainingPlanList", [])
        tid = positive_id(record.get("trainingId"))
        if tid and any(isinstance(p, dict) and positive_id(p.get("trainingId")) == tid for p in plans):
            continue
        plans.append({"trainingId": record.get("trainingId"), "type": record.get("type"),
                      "title": record.get("title"), "isFinish": 1, "source": "history",
                      "trainingTime": record.get("trainingTime"), "totalCapacity": record.get("totalCapacity"),
                      "calorie": record.get("calorie")})
    for day in by_date.values():
        for entry in day.get("trainingPlanList") or []:
            if isinstance(entry, dict) and (target := _calendar_open_with(entry)):
                entry["openWith"] = target
    return {"month": month, "displayUnit": app.api.unit, "days": [by_date[k] for k in sorted(by_date) if k]}


def _heart_rate_present(exercises: list[Exercise]) -> bool:
    return any(entry.get("maxHeartRate") for ex in exercises for entry in ex["setLog"])


def get_session_detail(app: App, training_id: int, type: int = 0) -> JsonObject:
    """The actual per-exercise log — sets, reps and weight per movement — for ONE completed session.
    `type` is optional and advisory: the session type is always resolved from this account's own
    history, so only sessions you own can be read. resolvedType:false means the id isn't in your
    history. Rowing/ski sessions add `cardio` (pace per 500m, speed, watts, calories/min); guided
    cardio adds per-interval rows, and rowing with recorded telemetry adds `rowing` — per-block
    stroke rate, pace, watts and how much of each block stayed inside its target stroke-rate band.
    Weights are already in displayUnit — never convert. Where provided, `personalBests` shows
    Speediance's weight, volume and 1RM flags when the session was saved, not current records.
    Missing flags do not prove a record wasn't set. Logged weights can reflect measured force,
    not the configured load (especially in chain mode). Mode and overload aren't recorded in the
    session; a modeHint is only an inference from the source template's matching recent write-back.
    Without it, the mode is unknown, not necessarily standard."""
    try:
        record = app.api.find_session(training_id)
    except SessionNotFound:
        return {"trainingId": int(training_id), "resolvedType": False, "displayUnit": app.api.unit,
                "exercises": [],
                "message": f"Session {training_id} isn't in this account's training history, so no detail was "
                           "fetched. Use a trainingId from get_calendar or get_athlete_snapshot."}
    if record.get("type") == MANUAL_TYPE:
        # Speediance stores no exercises for a manual record, but the user may have logged
        # them with log_off_machine_workout. Serve those rather than an empty breakdown.
        date = str(record.get("startTime", ""))[:10]
        sets = app.memory.offmachine_for_session(training_id=record["trainingId"], day=date)
        exercises = offmachine_adapt.as_exercises(sets)
        out = {"trainingId": int(record["trainingId"]), "title": record.get("title"),
               "date": date, "detailType": "manual",
               "resolvedType": True, "sessionType": MANUAL_TYPE, "displayUnit": app.api.unit,
               "exercises": exercises, "warnings": [],
               "durationSec": int(record.get("trainingTime") or 0),
               "calories": record.get("calorie"),
               "exerciseSource": "offmachine" if exercises else "none"}
        out["note"] = ("Logged off the machine. Speediance holds the day, duration and calories; the "
                       "exercise detail below is from the user's own off-machine log, so it DOES count "
                       "towards volume by muscle and personal bests."
                       if exercises else
                       "Logged off the machine through the Speediance app's manual entry. It counts as "
                       "a trained day, but Speediance stores no exercises for a manual record. Offer to "
                       "record what they did with log_off_machine_workout — that is what makes it count "
                       "towards volume and personal bests.")
        return out
    route, payload = app.api.session_payload(record)
    parsed = session_exercises(app, route, payload, record["trainingId"])
    if is_program(record):
        summary: JsonObject = {}
    elif route == FREE_ROUTE and isinstance(payload, dict):
        summary = payload
    else:
        summary = app.api.session_summary(route, record["trainingId"])
    out = {"trainingId": int(record["trainingId"]), "title": record.get("title"),
           "date": str(record.get("startTime", ""))[:10], "detailType": route, "resolvedType": True,
           "sessionType": record.get("type"), "displayUnit": app.api.unit,
           "exercises": parsed["exercises"], "warnings": parsed["warnings"],
           "heartRateAvailable": bool(find_uuid(route, payload)) and _heart_rate_present(parsed["exercises"])}
    if is_program(record) and not payload:
        out["detailStatus"] = "details_unavailable"
        parsed["warnings"].append("No completed sets returned for this course. Recording status is unknown.")
    if any("personalBests" in ex for ex in parsed["exercises"]):
        out["personalBests"] = [{"exercise": ex["name"], "kinds": ex["personalBests"]}
                                for ex in parsed["exercises"] if ex.get("personalBests")]
    if route == "cttTrainingInfoDetail" and _add_mode_hints(app, record, parsed["exercises"]):
        out["modeHintNote"] = MODE_HINT_NOTE
    if isinstance(payload, dict) and payload.get("showHeartGraph") and find_uuid(route, payload):
        out["heartRateAvailable"] = True
    if is_cardio(summary) or is_cardio(record):
        out["cardio"] = derive_cardio_stats({**record, **summary})
        guided = record.get("type") == 7
        if guided:
            out["intervals"] = intervals_from(app.api.free_intervals(record["trainingId"]))
        # Course and custom rowing carry per-point telemetry rather than interval rows. It is
        # keyed on the session uuid, and `existBoatingSkiDataGraph` says whether any was recorded.
        if not out.get("intervals") and _rowing_present(summary, payload, record):
            uuid = session_uuid(payload) or session_uuid(summary)
            if uuid:
                rowing = rowing_telemetry(app.api.rowing_graph(uuid))
                if rowing.get("available"):
                    out["rowing"] = rowing
        # A guided session already says what it has; the note is for the rest.
        if not guided and not out.get("intervals") and not out.get("rowing"):
            out["note"] = ROWING_GAP_NOTE
    return out


def _session_time(value: object) -> dt.datetime | None:
    try:
        return dt.datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _add_mode_hints(app: App, record: JsonObject, exercises: list[Exercise]) -> bool:
    template_id = record.get("templateId")
    created, started = _session_time(record.get("createTime")), _session_time(record.get("startTime"))
    if not template_id or not created or not started or not exercises:
        return False
    try:
        history = app.api.history_index(refresh=True)
        fresh = history.get(int(record["trainingId"]))
        if not fresh or any(fresh.get(k) != record.get(k) for k in ("templateId", "startTime", "createTime")):
            return False
        for r in history.values():
            if str(r.get("templateId")) != str(template_id) or str(r.get("trainingId")) == str(record["trainingId"]):
                continue
            other_start, other_create = _session_time(r.get("startTime")), _session_time(r.get("createTime"))
            if not other_start or other_start >= started or (other_create and other_create >= created):
                return False
        rows = [r for r in app.api.templates() if isinstance(r, dict) and str(r.get("id")) == str(template_id)]
        if len(rows) != 1 or not rows[0].get("code"):
            return False
        code = rows[0]["code"]
        detail = app.api.template(code)
    except (SpeedianceError, TypeError, ValueError, OverflowError):
        return False  # The hint is optional; the completed-session data remains useful.
    if not isinstance(detail, dict) or str(detail.get("id")) != str(template_id) or detail.get("code") != code:
        return False
    updated = _session_time(detail.get("updateTime"))
    if not updated or not created <= updated <= created + WRITEBACK_SLACK:
        return False
    movements = detail.get("actionLibraryList")
    if not isinstance(movements, list) or not all(isinstance(a, dict) for a in movements):
        return False
    try:
        movements = sorted(movements, key=lambda a: int(a.get("sort") or 0))
    except (TypeError, ValueError, OverflowError):
        return False
    groups = [str(a.get("groupId") or "") for a in movements]
    if (not all(groups) or len(set(groups)) != len(groups)
            or groups != [str(e.get("groupId") or "") for e in exercises]):
        return False
    hinted = False
    for action, exercise in zip(movements, exercises):
        modes = str(action.get("sportMode") or "").split(",")
        counts = str(action.get("setsAndReps") or "").split(",")
        sides = str(action.get("leftRight") or "").split(",")
        if (exercise.get("kind") != "reps" or exercise.get("skippedSets")
                or not len(modes) == len(counts) == len(sides) == exercise["sets"]
                or not all(m.strip() in ("1", "2", "3") for m in modes)):
            continue
        if any(c.strip() != str(s.get("targetReps")) or side.strip() != str(s.get("side") or 0)
               for c, side, s in zip(counts, sides, exercise["setLog"])):
            continue
        exercise["modeHint"] = [MODE_NAMES[int(m)] for m in modes]
        hinted = True
    return hinted


def _rowing_present(*sources: object) -> bool:
    """True when any session payload flags rowing/ski telemetry for this session."""
    return any(source.get("existBoatingSkiDataGraph") is True
               for source in sources if isinstance(source, dict))


def get_heart_rate(app: App, training_id: int) -> JsonObject:
    """Second-by-second heart rate for a watch-paired session: average, max, min and a series
    (downsampled to at most 600 points). available:false when no watch recorded it."""
    record = app.api.find_session(training_id)
    route, payload = app.api.session_payload(record)
    uuid = find_uuid(route, payload)
    if not uuid:
        return {"trainingId": int(training_id), "available": False,
                "reason": "No heart-rate recording for this session (no paired watch)."}
    values = heart_rate_values(app.api.heart_rate(uuid))
    if not values:
        return {"trainingId": int(training_id), "available": False,
                "reason": "Speediance returned no heart-rate samples for this session."}
    return {"trainingId": int(training_id), "available": True, "samples": len(values),
            "avg": round(sum(values) / len(values), 1), "max": max(values), "min": min(values),
            "series": downsample(values, HR_POINTS)}


class TrainingStats(TypedDict):
    start: str
    end: str
    displayUnit: str
    sessions: int
    strengthSessions: int
    trainingMinutes: int
    calories: float
    volume: float
    energyKJ: float
    note: str


def get_training_stats(app: App, start: str, end: str) -> TrainingStats:
    """Totals between two dates (YYYY-MM-DD, inclusive): gym sessions, strength sessions, training
    minutes, calories, volume and energy — for questions like "how was my week?"."""
    start = parse_date(start, "start")
    end = parse_date(end, "end")
    if start > end:
        raise ToolError("start must be on or before end.")
    stats = app.api.range_stats(start, end)
    rows = [r for r in app.api.history(start, end) if not is_health_import(r)]
    return {"start": start, "end": end, "displayUnit": app.api.unit,
            "sessions": len(rows),
            "strengthSessions": sum(1 for r in rows if (r.get("totalCapacity") or 0) > 0),
            "trainingMinutes": round((stats.get("trainingTime") or 0) / 60),
            "calories": stats.get("calorie") or 0,
            "volume": stats.get("totalCapacity") or 0,
            "energyKJ": round((stats.get("totalEnergy") or 0) / 1000, 1),
            "note": "Minutes, calories, volume and energy are Speediance's range totals, which include activity "
                    "imported from a connected phone health app. The session counts are gym sessions only."}


class TrainingWeek(TypedDict):
    start: str
    end: str
    sessions: int
    trainingDays: int
    trainingMinutes: int
    volume: float
    manualSessions: int
    phoneActivities: int


class WeeklySummary(TypedDict):
    displayUnit: str
    weeks: list[TrainingWeek]


def _weekly_metric(record: JsonObject, field: str) -> float:
    raw = record.get(field)
    if raw is None:
        return 0.0
    value = nonnegative(raw)
    if value == 0 and isinstance(raw, str) and raw.lstrip().startswith("-"):
        # A negative numeric string can underflow to -0.0 and bypass the float check.
        try:
            if not Decimal(raw).is_zero():
                value = None
        except InvalidOperation:
            value = None
    if value is None:
        raise ToolError(f"Speediance returned an invalid {field} in training history.")
    return value


def _weekly_total(records: list[JsonObject], field: str) -> float:
    total = sum((_weekly_metric(record, field) for record in records), 0.0)
    if not math.isfinite(total):
        raise ToolError(f"Speediance training history exceeds the supported weekly {field} total.")
    return total


def get_weekly_training_summary(
    app: App, weeks: Annotated[int, Field(strict=True, ge=1, le=52)] = 4,
) -> WeeklySummary:
    """Compare 1 to 52 Monday-to-Sunday weeks, oldest first, including empty weeks and
    the current week through today. Counts distinct training days and sums session minutes
    and volume in displayUnit from Speediance history. Sessions include manual entries
    (also counted in manualSessions). Phone imports only count toward phoneActivities.
    Local-only off-machine logs are excluded."""
    if type(weeks) is not int or not 1 <= weeks <= 52:
        raise ToolError("weeks must be a whole number between 1 and 52.")
    today = app.api.today()
    first = today - dt.timedelta(weeks=weeks - 1, days=today.weekday())
    buckets: list[list[JsonObject]] = [[] for _ in range(weeks)]
    history = app.api.history(first.isoformat(), today.isoformat())
    has_readable_date = False
    for record in history:
        timestamp = record.get("startTime")
        if not isinstance(timestamp, str):
            continue
        try:
            day = dt.date.fromisoformat(timestamp[:10])
        except ValueError:
            continue
        has_readable_date = True
        if first <= day <= today:
            buckets[(day - first).days // 7].append(record)
    if history and not has_readable_date:
        raise ToolError("Speediance returned unusable training history: no readable session dates.")

    result: list[TrainingWeek] = []
    for offset, records in enumerate(buckets):
        start = first + dt.timedelta(weeks=offset)
        trained = [r for r in records if not is_health_import(r)]
        result.append({
            "start": start.isoformat(),
            "end": min(start + dt.timedelta(days=6), today).isoformat(),
            "sessions": len(trained),
            "trainingDays": len({r["startTime"][:10] for r in trained}),
            "trainingMinutes": round(_weekly_total(trained, "trainingTime") / 60),
            "volume": round(_weekly_total(trained, "totalCapacity"), 2),
            "manualSessions": sum(r.get("type") == MANUAL_TYPE for r in trained),
            "phoneActivities": len(records) - len(trained),
        })
    return {"displayUnit": app.api.unit, "weeks": result}
