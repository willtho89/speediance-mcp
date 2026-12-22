"""The fixed training surface. Exclude identity, imported activity and destructive tools."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from ..models import JsonObject
from ..server import Tool
from ..tools import account, calendar, coaching, exercises, memory_tools, offmachine, sessions, workouts
from ..tools._common import parse_month
from ..tools.context import App
from .activity import completed


def _only(row: Mapping[str, object], *fields: str) -> JsonObject:
    return {key: row[key] for key in fields if key in row}


def check_connection(app: App) -> JsonObject:
    """Check the stored session before using training tools."""
    result = account.check_connection(app)
    return _only(result, "connected", "action", "displayUnit", "region")


def get_calendar(app: App, month: str) -> JsonObject:
    """List completed sessions and IDs for YYYY-MM. For reservations use get_planned_workouts."""
    month, first, last = parse_month(month)
    zone = UTC if app.coach_timezone == "UTC" else ZoneInfo(app.coach_timezone)
    confirmed, _ = completed(app.api, date.fromisoformat(first), date.fromisoformat(last), zone, datetime.now(zone))
    days: dict[str, list[JsonObject]] = {}
    for day, row in confirmed.values():
        days.setdefault(str(day), []).append(_only(row, "trainingId", "title", "type", "trainingTime", "totalCapacity"))
    return {"month": month, "displayUnit": app.api.unit,
            "days": [{"date": day, "trainingPlanList": days[day]} for day in sorted(days)]}


def get_session_detail(app: App, training_id: int) -> JsonObject:
    """Read exercises, weights and repetitions for a training_id from get_calendar."""
    result = sessions.get_session_detail(app, training_id)
    out = _only(result, "trainingId", "title", "date", "detailType", "resolvedType",
                "displayUnit", "warnings", "exerciseSource")
    out["exercises"] = []
    for exercise in result.get("exercises", []):
        summary = _only(exercise, "name", "groupId", "kind", "sets", "skippedSets",
                        "topWeight", "volume", "avgLoad", "avgLoadEstimated")
        summary["setLog"] = [_only(s, "setIndex", "reps", "targetReps", "seconds", "weight", "level", "side")
                             for s in exercise.get("setLog", [])]
        out["exercises"].append(summary)
    return out


def get_exercise_history(app: App, exercise: str = "", groupId: int = 0, limit: int = 12) -> JsonObject:
    """Weekly trend for a movement, oldest first. Ask for clarification on needsPick."""
    return exercises.get_exercise_history(app, exercise, groupId, min(max(limit, 1), 26))


def get_planned_workouts(app: App, month: str) -> JsonObject:
    """List workout reservations for YYYY-MM without importing health data."""
    month, _, _ = parse_month(month)
    planned = []
    for day in app.api.calendar(month, require_list=True):
        for plan in day.get("trainingPlanList") or []:
            if "isReservation" in plan and calendar.reservation_flag(plan["isReservation"]):
                planned.append({"date": day["date"], **_only(plan, "code", "templateId", "title")})
    return {"month": month, "workouts": planned}


def schedule_workout(app: App, date: str, code: str) -> JsonObject:
    """Schedule an existing custom workout on YYYY-MM-DD and verify the booking."""
    return {**calendar.schedule_workout(app, date, code), "verified": True}


def unschedule_workout(app: App, date: str, code: str) -> JsonObject:
    """Remove a reservation on YYYY-MM-DD and verify the change. Keeps the workout."""
    return {**calendar.unschedule_workout(app, date, code), "verified": True}


READS: tuple[Tool, ...] = (
    check_connection, get_calendar, get_session_detail, get_exercise_history, get_planned_workouts,
    workouts.list_my_workouts, workouts.get_workout, exercises.list_exercises, exercises.get_exercise,
    exercises.list_accessories, calendar.browse_programs, workouts.get_planned_session, coaching.get_strength_profile,
    coaching.suggest_load, coaching.get_muscle_balance, memory_tools.get_preferences,
    memory_tools.list_facts, offmachine.get_off_machine_log,
)
WRITES: tuple[Tool, ...] = (
    workouts.create_workout, workouts.update_workout, schedule_workout, unschedule_workout,
    offmachine.log_off_machine_workout, exercises.mark_exercise, memory_tools.set_preferences, memory_tools.remember_fact,
)
