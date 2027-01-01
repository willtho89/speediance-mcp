"""Read-only session telemetry and comparisons between cables."""

from __future__ import annotations

import datetime as dt
from statistics import mean
from typing import Annotated, NotRequired, TypedDict

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from ..models import JsonObject
from ..speediance.course_report import is_program
from ..speediance.parsing import is_cardio, nonnegative
from ..speediance.routes import FREE_ROUTE, MANUAL_TYPE
from ..speediance.telemetry import Rep, RepExercise, RepSet, Side, rep_exercises
from ._common import is_health_import
from .coaching import MAX_SESSIONS_SCANNED
from .context import App


def _traces(app: App, record: JsonObject, group_id: int) -> list[RepExercise] | None:
    if is_health_import(record) or record.get("type") == MANUAL_TYPE:
        return []
    route, payload = app.api.session_payload(record)
    if is_program(record) and not payload:
        return None
    if route == FREE_ROUTE and isinstance(payload, dict) and not payload.get("actionList") and not is_cardio(payload):
        payload = app.api.free_intervals(record["trainingId"])
    return rep_exercises(payload, group_id)


class RepAnalysis(TypedDict):
    detailStatus: NotRequired[str]
    trainingId: int
    displayUnit: str
    exercises: list[RepExercise]


def get_rep_analysis(app: App, training_id: int, group_id: int = 0) -> RepAnalysis:
    """Per-rep cable speed (m/s), power (W), travel (m) and Speediance's exercise scores
    for one session. Optionally select a movement by group_id. Left and right have independent
    sample positions. For mode-2 courses, details_unavailable means the set log itself is unavailable.
    Otherwise empty exercises means no matching telemetry."""
    record = app.api.find_session(training_id)
    exercises = _traces(app, record, group_id)
    result: RepAnalysis = {"trainingId": training_id, "displayUnit": app.api.unit, "exercises": exercises or []}
    if is_program(record) and not exercises:
        result["detailStatus"] = "details_unavailable" if exercises is None else "no_matching_telemetry"
    return result


class CableVelocity(TypedDict):
    peakSpeedMps: float
    lastSpeedMps: float | None
    lossPct: float | None
    vsFirstSetPct: float | None


class VelocitySet(TypedDict):
    setIndex: int
    left: CableVelocity | None
    right: CableVelocity | None


class VelocityExercise(TypedDict):
    groupId: int | None
    name: str
    sets: list[VelocitySet]


class VelocityReport(TypedDict):
    detailStatus: NotRequired[str]
    trainingId: int
    exercises: list[VelocityExercise]


def _loss(reference: float, current: float) -> float:
    return round(100 * (1 - current / reference), 1)


def _velocity(reps: list[Rep], count: int | None, first_peak: float | None) -> CableVelocity | None:
    speeds = [v for r in reps if (v := r["speedMps"]) is not None]
    if not speeds:
        return None
    peak = max(speeds)
    last = reps[-1]["speedMps"] if count is None or count == len(reps) else None
    return {"peakSpeedMps": peak, "lastSpeedMps": last,
            "lossPct": _loss(peak, last) if last is not None and len(speeds) > 1 else None,
            "vsFirstSetPct": _loss(first_peak, peak) if first_peak else None}


def get_velocity_loss(app: App, training_id: int, group_id: int = 0) -> VelocityReport:
    """Per cable, lossPct compares the final rep with the fastest in its set. vsFirstSetPct
    compares each peak with the first recorded peak for that cable and exercise. Negative means
    faster. Loads and modes can vary between sets. Optionally filter by group_id.
    details_unavailable means the set log itself is unavailable, so speed recording is unknown."""
    exercises: list[VelocityExercise] = []
    record = app.api.find_session(training_id)
    traces = _traces(app, record, group_id)
    for exercise in traces or []:
        first: dict[Side, float] = {}
        sets: list[VelocitySet] = []
        for trace in exercise["sets"]:
            entry: VelocitySet = {"setIndex": trace["setIndex"], "left": None, "right": None}
            for side in ("left", "right"):
                count = trace["leftCount"] if side == "left" else trace["rightCount"]
                velocity = _velocity(trace[side], count, first.get(side))
                if velocity:
                    first.setdefault(side, velocity["peakSpeedMps"])
                    entry[side] = velocity
            if entry["left"] or entry["right"]:
                sets.append(entry)
        if sets:
            exercises.append({"groupId": exercise["groupId"], "name": exercise["name"], "sets": sets})
    result: VelocityReport = {"trainingId": training_id, "exercises": exercises}
    if is_program(record) and not exercises:
        result["detailStatus"] = "details_unavailable" if traces is None else "no_matching_speeds"
    return result


class CableComparison(TypedDict):
    trainingId: int
    date: str
    groupId: int | None
    name: str
    sets: int
    leftWatts: float
    rightWatts: float
    gapPct: float


class StrengthBalance(TypedDict):
    sessionsScanned: int
    comparisons: list[CableComparison]


def _mean_power(trace: RepSet, side: Side) -> float | None:
    watts = [w for r in trace[side] if (w := r["watts"]) is not None]
    return mean(watts) if watts else None


def get_strength_balance(
    app: App, group_id: int = 0, days: Annotated[int, Field(strict=True, ge=1, le=90)] = 28,
) -> StrengthBalance:
    """Compare mean cable power over up to 10 recent weighted sessions, oldest first.
    Each bilateral set with equal constant loads and power on both sides gets equal weight.
    gapPct is the absolute gap relative to the higher mean. Cables measure machine output,
    not limb strength. Optionally select one exercise by group_id."""
    if type(days) is not int or not 1 <= days <= 90:
        raise ToolError("days must be a whole number between 1 and 90.")
    today = app.api.today()
    start = (today - dt.timedelta(days=days - 1)).isoformat()
    rows = app.api.history(start, today.isoformat())
    weighted = [r for r in rows if not is_health_import(r) and r.get("type") != MANUAL_TYPE
                and nonnegative(r.get("totalCapacity")) and start <= str(r.get("startTime"))[:10] <= today.isoformat()]
    recent = sorted(weighted, key=lambda r: str(r["startTime"]))[-MAX_SESSIONS_SCANNED:]
    comparisons: list[CableComparison] = []
    for record in recent:
        for exercise in _traces(app, record, group_id) or []:
            pairs = [(left, right) for trace in exercise["sets"] if trace["bilateralEqualLoad"]
                     and (left := _mean_power(trace, "left")) and (right := _mean_power(trace, "right"))]
            if not pairs:
                continue
            left_avg = mean(pair[0] for pair in pairs)
            right_avg = mean(pair[1] for pair in pairs)
            comparisons.append({
                "trainingId": int(record["trainingId"]), "date": str(record["startTime"])[:10],
                "groupId": exercise["groupId"], "name": exercise["name"], "sets": len(pairs),
                "leftWatts": round(left_avg, 1), "rightWatts": round(right_avg, 1),
                "gapPct": _loss(max(left_avg, right_avg), min(left_avg, right_avg)),
            })
    return {"sessionsScanned": len(recent), "comparisons": comparisons}
