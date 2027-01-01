"""Bind a completed mode-2 course to its own history and calendar before reading sets."""

from __future__ import annotations

import datetime as dt

from ..models import JsonObject
from .client import SpeedianceError
from .parsing import exercise_group_id as positive_id
from .parsing import parse_list_exercises

COURSE_DETAIL = "courseTrainingInfoDetail"


def is_program(record: JsonObject) -> bool:
    return positive_id(record.get("type")) == 6 and positive_id(record.get("courseMode")) == 2


def course_day(record: JsonObject) -> dt.date:
    try:
        return dt.date.fromisoformat(str(record["startTime"])[:10])
    except (KeyError, ValueError) as exc:
        raise SpeedianceError("Course history has no usable start date.") from exc


def bind_course(record: JsonObject, days: list[JsonObject]) -> int:
    tid = positive_id(record.get("trainingId"))
    date = course_day(record).isoformat()
    matches = [(day.get("date"), item) for day in days for item in (day.get("trainingPlanList") or [])
               if isinstance(item, dict) and positive_id(item.get("trainingId")) == tid]
    if not tid or not is_program(record) or len(matches) != 1:
        raise SpeedianceError("Course completion is missing or ambiguous.")
    matched_date, entry = matches[0]
    course = positive_id(entry.get("courseId"))
    if (not course or matched_date != date
            or positive_id(entry.get("isFinish")) != 1 or positive_id(entry.get("type")) != 2
            or positive_id(entry.get("courseMode")) != 2
            or (record.get("courseId") is not None and positive_id(record["courseId"]) != course)):
        raise SpeedianceError("Course completion does not match history.")
    return course


def checked_sets(data: object, tid: int, course: int) -> list[JsonObject]:
    """Accept only the existing list contract. A plan or an unknown wrapper is not a set log."""
    if not isinstance(data, list):
        raise SpeedianceError("Unexpected course detail structure.")

    def check_identity(obj: JsonObject) -> None:
        for field, expected in (("trainingId", tid), ("courseId", course)):
            if field in obj and positive_id(obj[field]) != expected:
                raise SpeedianceError("Course detail identity mismatch.")

    rows: list[JsonObject] = []
    for row in data:
        if not isinstance(row, dict) or not isinstance(row.get("finishedReps"), list):
            raise SpeedianceError("Unexpected course exercise structure.")
        check_identity(row)
        for item in row["finishedReps"]:
            if not isinstance(item, dict):
                raise SpeedianceError("Unexpected completed set structure.")
            check_identity(item)
            detail = item.get("trainingInfoDetail")
            if detail is not None:
                if not isinstance(detail, dict):
                    raise SpeedianceError("Unexpected set measurements.")
                check_identity(detail)
        rows.append(row)
    return rows if any(ex["setLog"] for ex in parse_list_exercises(rows)) else []
