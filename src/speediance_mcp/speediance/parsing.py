"""Pure parsing of Speediance session payloads. No I/O.

Rules (spec §8): weights stay in the account's display unit; on dual-cable movements `weights`
is derived force telemetry, so the side arrays win; telemetry arrays are ragged, so each series
is read on its own; `maxHeartRate: 0` means "no watch".
"""

from __future__ import annotations

import math
from itertools import groupby, pairwise
from typing import TypedDict

from ..models import Exercise, ExerciseKind, JsonObject, ParsedSession, SetLog
from .routes import FREE_ROUTE


def nonnegative(value: object) -> float | None:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def whole_number(value: object) -> int | None:
    number = nonnegative(value)
    return int(number) if number is not None and float(number).is_integer() else None


def exercise_group_id(value: object) -> int | None:
    """Normalize a positive library ID without rounding or treating bool as int."""
    if isinstance(value, str):
        value = value.strip()
        if not value.isascii() or not value.isdecimal():
            return None
        try:
            value = int(value)
        except ValueError:
            return None
    return value if type(value) is int and value > 0 else None


def _num(value: object) -> float | None:
    if not isinstance(value, (int, float, str)):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def nums(value: object) -> list[float]:
    """A telemetry series as floats; accepts a list or a CSV string. Non-numbers are dropped."""
    if not isinstance(value, (str, list, tuple)):
        return []
    parts = value.split(",") if isinstance(value, str) else value
    out = []
    for part in parts:
        number = _num(part)
        if number is not None:
            out.append(number)
    return out


def kind_of(item: JsonObject) -> ExerciseKind:
    """'reps', 'timed', or 'level' (Vita) — decides what a set's numbers mean."""
    method = item.get("completionMethod")
    if method == 5 or item.get("dataStatType") == 6:
        return "level"
    if method in (0, 2):
        return "timed"
    return "reps"


def _side(value: int | str | None) -> int | None:
    if value is None:
        return None
    try:
        side = int(value)
    except (TypeError, ValueError):
        return None
    return side if side in (1, 2) else None


def _heart(value: float | str | None) -> float | None:
    number = _num(value)
    return number if number and number > 0 else None


def set_load(detail: JsonObject, side: int | None, *, is_barbell: bool = False) -> float | None:
    """The resistance of one set: side arrays first, `weights` only as a fallback.

    A pinned side (1/2) takes that side's max unless the movement is explicitly a barbell: the
    side then selects a limb, not a cable. Sum both cable maxima for a barbell or unpinned set —
    never zip the two arrays by index, they're independent ragged telemetry series.
    """
    left = nums(detail.get("leftWeights"))
    right = nums(detail.get("rightWeights"))
    if not is_barbell and side == 1 and left:
        return max(left)
    if not is_barbell and side == 2 and right:
        return max(right)
    if left and right:
        return max(left) + max(right)
    if left or right:
        return max(left or right)
    weights = nums(detail.get("weights"))
    return max(weights) if weights else None


def _list_set(kind: ExerciseKind, raw: JsonObject, index: int, *, is_barbell: bool = False) -> SetLog:
    detail = raw.get("trainingInfoDetail") or {}
    done = int(_num(raw.get("finishedCount")) or 0)
    target = int(_num(raw.get("targetCount")) or 0)
    seconds = int(_num(raw.get("time")) or 0)
    side = _side(raw.get("leftRight", detail.get("leftRight")))
    entry: SetLog = {
        "setIndex": index,
        "reps": done if kind != "timed" else None,
        "targetReps": target if kind == "reps" else None,
        "seconds": seconds,
        "weight": None,
        "level": None,
        "side": side,
        "maxHeartRate": _heart(raw.get("maxHeartRate")),
    }
    if kind == "reps":
        load = set_load(detail, side, is_barbell=is_barbell)
        entry["weight"] = round(load, 1) if load is not None else None
    if kind == "level":
        levels = nums(raw.get("level")) or nums(detail.get("level"))
        entry["level"] = int(max(levels)) if levels else None
    if distance := _num(raw.get("distance")):
        entry["distance"] = distance
    if pace := _num(raw.get("pace")):
        entry["pace"] = pace
    if spm := _num(raw.get("spm")):
        entry["strokeRate"] = spm
    return entry


def summarize_sets(name: str | None, group_id: int | None, kind: ExerciseKind, entries: list[SetLog]) -> Exercise:
    """Count completed sets and compute loads in the account's display unit."""
    worked = [e for e in entries if (e["reps"] if kind == "reps" else e["seconds"])]
    for number, entry in enumerate(worked, 1):
        entry["setIndex"] = number
    weights = [e["weight"] for e in worked if e["weight"] is not None]
    volume = sum((e["reps"] or 0) * (e["weight"] or 0) for e in worked) if kind == "reps" else 0.0
    return {
        "name": name or "Exercise (not picked in app)",
        "groupId": group_id,
        "kind": kind,
        "sets": len(worked),
        "skippedSets": len(entries) - len(worked),
        "reps": [e["reps"] for e in worked],
        "weights": weights,
        "setLog": worked,
        "topWeight": max(weights) if weights else None,
        "volume": round(volume, 1),
        "avgLoad": round(sum(weights) / len(weights), 1) if weights else None,
        "avgLoadEstimated": False,
    }


PB_FLAGS = (("maxWeightPr", "weight"), ("totalCapacityPr", "volume"), ("oneRepMaxPr", "1RM"))


def parse_list_exercises(payload: object) -> list[Exercise]:
    """Custom-template, course and AI routes: a list of exercises with `finishedReps`."""
    out: list[Exercise] = []
    for raw in payload if isinstance(payload, list) else ():
        if not isinstance(raw, dict):
            continue
        kind = kind_of(raw)
        is_barbell = raw.get("isBarbell") in (1, "1")
        entries = [_list_set(kind, s, i, is_barbell=is_barbell) for i, s in enumerate(raw.get("finishedReps") or [], 1)
                   if isinstance(s, dict)]
        group_id = exercise_group_id(raw.get("actionLibraryGroupId"))
        exercise = summarize_sets(raw.get("actionLibraryName"), group_id, kind, entries)
        # These are service flags (observed on custom sessions), not records computed from sets.
        flags = [(raw.get(key), label) for key, label in PB_FLAGS]
        if any(value in (0, 1, "0", "1") for value, _ in flags):
            exercise["personalBests"] = [label for value, label in flags if value in (1, "1")]
        out.append(exercise)
    return out


# --- Free Lift -----------------------------------------------------------------

SCALE_TOLERANCE = 0.01
KG_LB_SCALE = 2.2


def free_scale(payload: JsonObject) -> tuple[float, str | None]:
    """Free Lift set capacities are x2.2 on kg accounts and unscaled on lb accounts.

    Reconcile the sets' capacity sum against the session's own total instead of guessing.
    Only capacity is scaled: a set's `summary.weight` is already in the display unit (on a kg
    account a 22 kg set has weight 22, capacity and rawRepList weights x2.2 — verified live
    2026-10-26).
    """
    total = _num(payload.get("totalCapacity")) or 0.0
    raw = sum(_num((st.get("summary") or {}).get("totalCapacity")) or 0.0
              for action in payload.get("actionList") or [] for st in action.get("setList") or [])
    if total <= 0 or raw <= 0:
        return 1.0, None
    if abs(raw - total) <= SCALE_TOLERANCE * total:
        return 1.0, None
    if abs(raw / KG_LB_SCALE - total) <= SCALE_TOLERANCE * total:
        return KG_LB_SCALE, None
    return 1.0, (f"Free Lift loads didn't reconcile with the session total (sets sum to {raw:.1f}, "
                 f"session reports {total:.1f}); showing the raw values.")


def parse_free_exercises(payload: object) -> tuple[list[Exercise], list[str]]:
    """`freeTraining`: one object with actionList[].setList[] (summary + rawRepList)."""
    if not isinstance(payload, dict):
        return [], []
    _, warning = free_scale(payload)
    out = []
    for action in payload.get("actionList") or []:
        kind = kind_of(action)
        entries: list[SetLog] = []
        for index, st in enumerate(action.get("setList") or [], 1):
            summary = st.get("summary") or {}
            done = int(_num(summary.get("finishedCount")) or 0)
            seconds = int(_num(summary.get("time")) or 0)
            weight = _num(summary.get("weight")) if kind == "reps" else None
            entries.append({
                "setIndex": index,
                "reps": done if kind != "timed" else None,
                "targetReps": None,
                "seconds": seconds,
                "weight": round(weight, 1) if weight is not None else None,
                "level": None,
                "side": _side(summary.get("leftRight")),
                "maxHeartRate": _heart(summary.get("maxHeartRate")),
            })
        group_id = exercise_group_id(action.get("groupId"))
        out.append(summarize_sets(action.get("actionLibraryName"), group_id, kind, entries))
    return out, ([warning] if warning else [])


def normalize_session(route: str, payload: object) -> ParsedSession:
    if route == FREE_ROUTE:
        exercises, warnings = parse_free_exercises(payload)
    else:
        exercises, warnings = parse_list_exercises(payload if isinstance(payload, list) else []), []
    return {"exercises": exercises, "warnings": warnings}


def session_uuid(payload: object) -> str | None:
    """The session's recording id, whatever it is used for.

    Unlike `find_uuid`, this does NOT consult `showHeartGraph`. A rowing session
    routinely has no watch recording (`showHeartGraph` 0) while still carrying the
    uuid that the rowing-telemetry endpoint is keyed on.
    """
    if isinstance(payload, dict):
        uuid = payload.get("uuid")
        return uuid if isinstance(uuid, str) and uuid else None
    for raw in payload if isinstance(payload, list) else ():
        if not isinstance(raw, dict):
            continue
        for st in raw.get("finishedReps") or []:
            uuid = (st.get("trainingInfoDetail") or {}).get("uuid") if isinstance(st, dict) else None
            if isinstance(uuid, str) and uuid:
                return uuid
    return None


def find_uuid(route: str, payload: object) -> str | None:
    """The watch recording id used by the heart-rate graph endpoint, if any."""
    if isinstance(payload, dict) and payload.get("showHeartGraph") in (0, False):
        return None
    return session_uuid(payload)


# --- cardio --------------------------------------------------------------------

def _round(value: float, digits: int) -> float:
    """Round half up."""
    factor = 10.0 ** digits
    return math.floor(value * factor + 0.5) / factor


def is_cardio(data: JsonObject) -> bool:
    return ((_num(data.get("totalDistance")) or 0) > 0
            or data.get("existBoatingSkiDataGraph") is True
            or data.get("courseType") == 2)


def derive_cardio_stats(summary: JsonObject) -> JsonObject:
    """Session totals -> rowing/ski metrics. Missing or zero inputs give None, never NaN."""
    duration = _num(summary.get("trainingTime"))
    distance = _num(summary.get("totalDistance"))
    calories = _num(summary.get("calorie"))
    energy = _num(summary.get("totalEnergy"))
    pace = speed = calories_per_min = watts = None
    if duration is not None and duration > 0:
        if distance is not None and distance > 0:
            pace = _round(duration / (distance / 500.0), 1)
            speed = _round(distance / duration, 2)
        if calories is not None:
            calories_per_min = _round(calories / (duration / 60.0), 1)
        if energy is not None and energy > 0:
            watts = int(_round(energy / duration, 0))
    return {
        "durationSec": int(duration) if duration is not None else None,
        "distanceM": _round(distance, 2) if distance is not None else None,
        "pace500": pace,
        "speedMs": speed,
        "calorie": calories,
        "calPerMin": calories_per_min,
        "energyKJ": _round(energy / 1000.0, 1) if energy is not None else None,
        "avgWatts": watts,
        "completion": _num(summary.get("completionRate")),
        "rpe": _num(summary.get("rpe")),
    }


def intervals_from(payload: object) -> list[JsonObject]:
    """Per-interval rows for guided cardio (the `freeTrainingDetail` route)."""
    out: list[JsonObject] = []
    for raw in payload if isinstance(payload, list) else ():
        if not isinstance(raw, dict):
            continue
        for st in raw.get("finishedReps") or []:
            seconds = _num(st.get("time")) or 0
            distance = _num(st.get("distance")) or 0
            if seconds <= 0:
                continue
            out.append({
                "interval": len(out) + 1,
                "seconds": int(seconds),
                "distanceM": _round(distance, 1) if distance else None,
                "pace500": _round(seconds / (distance / 500.0), 1) if distance > 0 else None,
                "strokeRate": _num(st.get("spm")) or None,
                "maxHeartRate": _heart(st.get("maxHeartRate")),
            })
    return out


# --- rowing / ski telemetry ------------------------------------------------------

# Fields of one `pointDataList` sample from `app/boatingSkiDataGraph/{uuid}`.
_ROW_BAND = ("minSpm", "maxSpm", "minResistance", "maxResistance")


class RowingPoint(TypedDict):
    time: int
    strokeRate: float
    pace500: float | None
    watts: float | None
    resistance: float | None
    band: tuple[float | None, ...]


def _rowing_points(data: object) -> list[RowingPoint]:
    """Normalise `pointDataList` into time-ordered samples, dropping unusable ones."""
    raw = data.get("pointDataList") if isinstance(data, dict) else data
    points: list[RowingPoint] = []
    for item in raw if isinstance(raw, list) else ():
        if not isinstance(item, dict):
            continue
        seconds = _num(item.get("time"))
        if seconds is None:
            continue
        points.append({
            "time": int(seconds),
            "strokeRate": _num(item.get("spm")) or 0,
            "pace500": _num(item.get("pace")),
            "watts": _num(item.get("power")),
            "resistance": _num(item.get("resistance")),
            "band": tuple(_num(item.get(key)) for key in _ROW_BAND),
        })
    points.sort(key=lambda p: p["time"])
    return points


def _sample_seconds(points: list[RowingPoint]) -> int:
    """The gap between samples, as the smallest positive step seen (they are evenly spaced)."""
    gaps = [b["time"] - a["time"] for a, b in pairwise(points) if b["time"] > a["time"]]
    return int(min(gaps)) if gaps else 0


def _rowing_stats(points: list[RowingPoint], sample_seconds: int) -> JsonObject:
    """Averages over STROKING samples only.

    A sample with `strokeRate` 0 is the athlete not pulling — the flywheel spin-up at
    the start, a pause, or the cool-down. Its `pace` reads slow (the wheel coasting)
    and would drag every average toward a number never actually rowed, so those
    samples are counted as rest and excluded from the rates below.
    """
    working = [p for p in points if p["strokeRate"] > 0]
    rates = [p["strokeRate"] for p in working]
    paces = [p["pace500"] for p in working if p["pace500"] and p["pace500"] > 0]
    watts = [p["watts"] for p in working if p["watts"] is not None]
    return {
        "workingSec": len(working) * sample_seconds,
        "restingSec": (len(points) - len(working)) * sample_seconds,
        "avgStrokeRate": _round(sum(rates) / len(rates), 1) if rates else None,
        "maxStrokeRate": _round(max(rates), 1) if rates else None,
        # Lower pace is faster, so the best pace is the minimum.
        "avgPace500": _round(sum(paces) / len(paces), 1) if paces else None,
        "bestPace500": _round(min(paces), 1) if paces else None,
        "avgWatts": int(_round(sum(watts) / len(watts), 0)) if watts else None,
        "maxWatts": int(_round(max(watts), 0)) if watts else None,
    }


def rowing_telemetry(data: object) -> JsonObject:
    """`app/boatingSkiDataGraph/{uuid}` -> per-block rowing/ski detail.

    The samples carry the workout's programmed target band (`minSpm`/`maxSpm` and
    the resistance pair) at each moment, so a change in that band marks the
    boundary between one programmed piece and the next. Blocks are cut there, and
    each reports how much of its stroking time was actually inside the band.
    """
    points = _rowing_points(data)
    if not points:
        return {"available": False,
                "reason": "No rowing telemetry for this session (the machine recorded no samples)."}
    sample_seconds = _sample_seconds(points)
    blocks = groupby(points, key=lambda p: p["band"])
    out_blocks = []
    for number, (band, samples) in enumerate(blocks, 1):
        members = list(samples)
        min_spm, max_spm, min_res, max_res = band
        stats = _rowing_stats(members, sample_seconds)
        # No band is distinct from being outside one.
        target_rate = target_resistance = in_target = None
        if min_spm is not None and max_spm is not None:
            target_rate = f"{int(min_spm)}-{int(max_spm)}"
            rates = [p["strokeRate"] for p in members if p["strokeRate"] > 0]
            if rates:
                hits = sum(min_spm <= rate <= max_spm for rate in rates)
                in_target = _round(100.0 * hits / len(rates), 1)
        if min_res is not None and max_res is not None:
            target_resistance = f"{int(min_res)}-{int(max_res)}"
        out_blocks.append({
            "block": number,
            "startSec": members[0]["time"],
            "endSec": members[-1]["time"] + sample_seconds,
            "seconds": len(members) * sample_seconds,
            "targetStrokeRate": target_rate,
            "targetResistance": target_resistance,
            "inTargetPercent": in_target,
            **stats,
        })

    overall = _rowing_stats(points, sample_seconds)
    return {"available": True, "samples": len(points), "sampleSeconds": sample_seconds,
            "durationSec": points[-1]["time"] + sample_seconds, **overall, "blocks": out_blocks}


# --- heart rate and strength math ------------------------------------------------

_HR_KEYS = ("heart", "hr", "bpm", "value", "rate")


def heart_rate_values(data: object) -> list[float]:
    """Pull positive heart-rate samples out of the graph payload, whatever its exact shape."""
    items = data
    if isinstance(data, dict):
        items = next((v for v in data.values() if isinstance(v, list)), [])
    out = []
    for item in items if isinstance(items, list) else ():
        value = None
        if isinstance(item, (int, float)) and not isinstance(item, bool):
            value = float(item)
        elif isinstance(item, dict):
            for key, raw in item.items():
                if isinstance(raw, (int, float)) and not isinstance(raw, bool) \
                        and any(k in key.lower() for k in _HR_KEYS):
                    value = float(raw)
                    break
        if value is not None and value > 0:
            out.append(value)
    return out


def downsample[T](values: list[T], limit: int) -> list[T]:
    if len(values) <= limit:
        return list(values)
    step = math.ceil(len(values) / limit)
    return list(values[::step])


def epley(weight: float | str | None, reps: int | str | None) -> float:
    """Estimated one-rep max: weight x (1 + reps/30)."""
    w = _num(weight) or 0.0
    r = int(reps or 0)
    if w <= 0 or r <= 0:
        return 0.0
    return w if r == 1 else w * (1 + r / 30.0)


def round_half(value: float) -> float:
    """Round to the nearest 0.5 (the machine's load increment)."""
    return math.floor(value * 2 + 0.5) / 2
