from __future__ import annotations

from datetime import date as calendar_date
from typing import Annotated

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from ..models import JsonObject
from ..speediance.api import CatalogPageError
from ..speediance.client import AuthExpired, SpeedianceError
from ._common import parse_date
from .context import App
from .workouts import _row_by_code


def _reserve(app: App, date: str, code: str, status: int) -> JsonObject:
    date = parse_date(date)
    row = _row_by_code(app, code)
    app.api.reserve(date, row["code"], status)
    return {"date": date, "code": row["code"], "name": row.get("name")}


def _booked_courses(app: App, date: str) -> list[JsonObject]:
    bookings: list[JsonObject] = []
    for day in app.api.calendar(date[:7], require_list=True):
        try:
            day_text = day["date"]
            if calendar_date.fromisoformat(day_text).isoformat() != day_text:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise SpeedianceError("Speediance returned an invalid calendar day.") from None
        if day_text != date:
            continue
        entries = day.get("trainingPlanList")
        if entries is None:
            continue
        if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
            raise SpeedianceError("Speediance returned invalid calendar entries.")
        bookings.extend(entry for entry in entries if entry.get("isReservation"))
    return bookings


def _reserve_course(app: App, date: str, code: str, add: bool) -> JsonObject:
    date = parse_date(date)
    if add:
        try:
            row = next((r for r in app.api.courses() if r.get("code") == code), None)
        except CatalogPageError as exc:
            raise ToolError(str(exc)) from exc
        if row is None:
            raise ToolError(f"No official course with courseCode {code!r}. Find one with browse_programs.")
        name = row.get("courseTitle")
    else:
        row = next((r for r in _booked_courses(app, date) if r.get("code") == code and r.get("courseReservationId")), None)
        if row is None:
            raise ToolError(f"No course {code!r} is booked on {date}. Check get_calendar.")
        name = row.get("title")
    existing_id = None if add else str(row["courseReservationId"])
    if not app.api.reserve_course(date, code, int(add)):
        raise ToolError(f"Speediance did not accept the course {'booking' if add else 'removal'} for {date}.")
    try:
        bookings = _booked_courses(app, date)
        if add:
            present = any(r.get("code") == code and r.get("courseReservationId") for r in bookings)
        else:
            present = any(r.get("code") == code or str(r.get("courseReservationId")) == existing_id for r in bookings)
    except SpeedianceError as exc:
        raise ToolError("Speediance accepted the request, but the calendar could not confirm the change. "
                        "Check the Speediance app before retrying.") from exc
    return {"date": date, "courseCode": code, "name": name, "verified": present == add}


def _change_reservation(app: App, date: str, code: str | None, course_code: str | None, add: bool) -> JsonObject:
    if course_code is not None:
        if code is not None or not isinstance(course_code, str) or not course_code.strip():
            raise ToolError("Pass exactly one nonblank selector: `code` or `course_code`.")
        reservation = _reserve_course(app, date, course_code.strip(), add)
    else:
        if code is None or not str(code).strip():
            raise ToolError("Pass exactly one nonblank selector: `code` or `course_code`.")
        reservation = _reserve(app, date, code, int(add))
    return {("scheduled" if add else "unscheduled"): True, **reservation}


def schedule_workout(app: App, date: str, code: str | None = None, add: bool = True,
                     course_code: str | None = None) -> JsonObject:
    """Book a workout on a day (YYYY-MM-DD), or remove it with add=false. Pass exactly one
    selector: `code` from list_my_workouts or `course_code` (courseCode from browse_programs).
    Only book or remove a course when requested. For courses, check `verified` after the change.
    """
    return _change_reservation(app, date, code, course_code, add)


def unschedule_workout(app: App, date: str, code: str | None = None, course_code: str | None = None) -> JsonObject:
    """Remove a booking from a day (YYYY-MM-DD). Use its template `code` or the official
    course `code` from get_calendar as `course_code`, not both. For courses, check `verified`.
    """
    return _change_reservation(app, date, code, course_code, False)


def _scalars(record: JsonObject) -> JsonObject:
    return {k: v for k, v in record.items() if not isinstance(v, (dict, list)) and v not in (None, "")}


def _names(items: list[object]) -> list[str | int | None]:
    return [i.get("name") or i.get("title") or i.get("id") for i in items[:50] if isinstance(i, dict)]


def _dict_rows(items: object) -> list[JsonObject]:
    return [row for row in items if isinstance(row, dict)] if isinstance(items, list) else []


def _categories(course: JsonObject) -> list[str]:
    return [name for row in _dict_rows(course.get("categoryList"))
            if isinstance(name := row.get("categoryName"), str) and name]


def _course_row(c: JsonObject) -> JsonObject:
    cid = c.get("id")
    return {"courseCode": c.get("code"), "courseId": cid if type(cid) is int and cid > 0 else None,
            "title": c.get("courseTitle"), "minutes": c.get("durationMinute"),
            "difficulty": c.get("difficultyId")}


def _schedule(program: JsonObject) -> list[JsonObject]:
    weeks = program.get("exclusivePlanWeekList")
    if not isinstance(weeks, list):
        return []
    return [{"week": n, "days": [
        {"day": day.get("day"), "courses": [_course_row(c) for c in _dict_rows(day.get("courseList"))]}
        for day in _dict_rows(week.get("exclusivePlanDayList"))
    ]} for n, week in enumerate(weeks, 1) if isinstance(week, dict)]


def _next_offset(count: int, end: int) -> int | None:
    return end if end < count else None


def browse_programs(app: App, query: str = "", program_id: int = 0,
                    offset: Annotated[int, Field(strict=True, ge=0)] = 0,
                    limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 50) -> JsonObject:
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
        try:
            courses = app.api.courses()
        except AuthExpired:
            raise
        except (CatalogPageError, SpeedianceError):
            return {**result, "courseSearchError": "Could not read the course catalog. The program results are complete."}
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
