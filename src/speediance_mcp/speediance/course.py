"""Parse official course prescriptions without using template defaults."""

from __future__ import annotations

import math
from collections.abc import Sequence

from ..models import JsonObject
from .parsing import kind_of


def _number(value: object) -> float | None:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _whole(value: object) -> int | None:
    number = _number(value)
    return int(number) if number is not None and float(number).is_integer() else None


def _column(value: object) -> Sequence[object]:
    if isinstance(value, str):
        return value.split(",") if value.strip() else []
    if isinstance(value, list):
        return value
    return [value] if type(value) in (int, float) else []


def _at(column: Sequence[object], index: int) -> object:
    return column[index] if index < len(column) else None


def _sets(action: JsonObject, kind: str | None) -> list[JsonObject]:
    counts = _column(action.get("setsAndReps"))
    weights = _column(action.get("weights"))
    rests = _column(action.get("breakTime2")) or _column(action.get("breakTime"))
    sides = _column(action.get("leftRight"))
    levels = _column(action.get("level"))
    key = {"reps": "reps", "timed": "seconds", "level": "seconds"}.get(kind or "", "count")
    rows = []
    for i, raw in enumerate(counts):
        count = _whole(raw)
        if count is None:
            continue  # Preserve the indices of the remaining sets across CSV columns.
        side = _whole(_at(sides, i))
        row = {key: count, "weight": _number(_at(weights, i)),
               "side": side if side in (1, 2) else None, "rest": _whole(_at(rests, i))}
        if kind == "level":
            row["level"] = _whole(_at(levels, i))
        rows.append(row)
    return rows


def course_actions(detail: JsonObject) -> list[JsonObject]:
    rows = detail.get("actionLibraryList")
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def group_id(action: JsonObject) -> int | None:
    gid = action.get("groupId")
    return gid if type(gid) is int and gid > 0 else None


def read_course(detail: JsonObject, actions: list[JsonObject], groups: list[JsonObject]) -> JsonObject:
    """Use course action order and the matching library group, not the action's id or countType."""
    kinds = {group["id"]: kind_of(group) for group in groups if type(group.get("id")) is int
             and (type(group.get("completionMethod")) is int or group.get("dataStatType") == 6)}
    exercises = []
    for action in actions:
        gid = group_id(action)
        kind = kinds.get(gid) if gid is not None else None
        row = {"name": action.get("title") or "", "groupId": gid, "sets": _sets(action, kind)}
        if kind is not None:
            row["kind"] = kind
        exercises.append(row)
    return {"courseId": detail["id"], "courseCode": detail.get("code"), "name": detail.get("courseTitle"),
            "description": detail.get("courseContext"), "category": detail.get("categoryName"),
            "difficulty": detail.get("difficultyId"), "durationMinute": detail.get("durationMinute"),
            "exercises": exercises}
