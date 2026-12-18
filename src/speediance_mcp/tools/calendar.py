from __future__ import annotations

from typing import Annotated

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from ..speediance.api import CatalogPageError
from ._common import parse_date
from .workouts import _row_by_code


def _reserve(app, date: str, code: str, status: int) -> dict:
    date = parse_date(date)
    row = _row_by_code(app, code)
    app.api.reserve(date, row["code"], status)
    return {"date": date, "code": row["code"], "name": row.get("name")}


def schedule_workout(app, date: str, code: str, add: bool = True) -> dict:
    """Put a saved template (by `code`, from list_my_workouts) on a day (YYYY-MM-DD), or take it off
    with add=false."""
    if not add:
        return unschedule_workout(app, date, code)
    return {"scheduled": True, **_reserve(app, date, code, 1)}


def unschedule_workout(app, date: str, code: str) -> dict:
    """Take a scheduled template off a day (YYYY-MM-DD)."""
    return {"unscheduled": True, **_reserve(app, date, code, 0)}


def _scalars(record: dict) -> dict:
    return {k: v for k, v in record.items() if not isinstance(v, (dict, list)) and v not in (None, "")}


def _names(items: list) -> list:
    return [i.get("name") or i.get("title") or i.get("id") for i in items[:50] if isinstance(i, dict)]


def _dict_rows(items: object) -> list[dict]:
    return [row for row in items if isinstance(row, dict)] if isinstance(items, list) else []


def _categories(course: dict) -> list[str]:
    return [name for row in _dict_rows(course.get("categoryList"))
            if isinstance(name := row.get("categoryName"), str) and name]


def _course_row(c: dict) -> dict:
    cid = c.get("id")
    return {"courseCode": c.get("code"), "courseId": cid if type(cid) is int and cid > 0 else None,
            "title": c.get("courseTitle"), "minutes": c.get("durationMinute"),
            "difficulty": c.get("difficultyId")}


def _schedule(program: dict) -> list[dict]:
    weeks = program.get("exclusivePlanWeekList")
    if not isinstance(weeks, list):
        return []
    return [{"week": n, "days": [
        {"day": day.get("day"), "courses": [_course_row(c) for c in _dict_rows(day.get("courseList"))]}
        for day in _dict_rows(week.get("exclusivePlanDayList"))
    ]} for n, week in enumerate(weeks, 1) if isinstance(week, dict)]


def _next_offset(count: int, end: int) -> int | None:
    return end if end < count else None


def browse_programs(app, query: str = "", program_id: int = 0,
                    offset: Annotated[int, Field(strict=True, ge=0)] = 0,
                    limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 50) -> dict:
    """Browse official programs and, with a search query, courses by title, category or exact courseCode.

    In list mode, offset is zero-based and limit is 1–100 per list (default 50).
    Use nextOffset or courseNextOffset to continue the corresponding list with the same query.
    With program_id, returns details, structure and a week/day schedule with courseCode and courseId.
    """
    if type(offset) is not int or offset < 0:
        raise ToolError("offset must be a non-negative integer.")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ToolError("limit must be an integer from 1 through 100.")
    if program_id:
        program = app.api.program(program_id)
        if not isinstance(program, dict) or not program:
            raise ToolError(f"No program with id {program_id}.")
        return {"program": _scalars(program),
                "structure": {k: _names(v) for k, v in program.items() if isinstance(v, list)},
                "schedule": _schedule(program)}
    needle = str(query or "").lower().strip()
    try:
        programs = app.api.programs()
        courses = app.api.courses() if needle else []
    except CatalogPageError as exc:
        raise ToolError(str(exc)) from exc
    rows = []
    for p in programs:
        name, description = str(p.get("name") or ""), str(p.get("description") or "")
        if needle and needle not in name.lower() and needle not in description.lower():
            continue
        rows.append({"id": p.get("id"), "name": name, "description": description[:240],
                     "weeks": p.get("weekCount"), "sessionsPerWeek": p.get("weekTrainingFrequency"),
                     "difficulty": p.get("difficultyId"), "available": p.get("isPermission")})
    end = offset + limit
    result = {"count": len(rows), "programs": rows[offset:end], "nextOffset": _next_offset(len(rows), end)}
    if needle:
        matches = []
        for course in courses:
            categories = _categories(course)
            if (needle in str(course.get("courseTitle") or "").lower()
                    or needle == str(course.get("code") or "").lower()
                    or any(needle in name.lower() for name in categories)):
                matches.append({**_course_row(course), "categories": categories})
        result.update(courseCount=len(matches), courses=matches[offset:end],
                      courseNextOffset=_next_offset(len(matches), end))
    return result
