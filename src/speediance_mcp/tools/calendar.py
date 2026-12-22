from __future__ import annotations

from collections.abc import Callable
from datetime import date as calendar_date
from typing import Annotated

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from ..models import JsonObject
from ..speediance.api import PLAN_CALENDAR_TYPES, CatalogPageError, SpeedianceAPI
from ..speediance.client import AuthExpired, SpeedianceError
from ._common import parse_date
from ._template_identity import (
    CHECK_BEFORE_RETRY,
    TemplateRow,
    pin_template_scope,
    positive_id,
    select_template,
    template_pair,
    template_rows,
    template_write_error,
    valid_code,
)
from .context import App


def _calendar_flag(entry: JsonObject, key: str) -> bool | None:
    if key not in entry:
        return None
    flag = entry[key]
    if type(flag) not in (int, bool) or flag not in (0, 1):
        raise SpeedianceError(f"Speediance returned an invalid calendar {key} flag.")
    return bool(flag)


def _has_calendar_id(entry: JsonObject, key: str) -> bool:
    value = entry.get(key)
    # Some non-template rows use a zero placeholder for the inapplicable ID.
    return value is not None and not (type(value) in (str, int) and value in (0, "0"))


def _template_booking_state(entry: JsonObject, template_id: int, code: str) -> tuple[bool, bool | None]:
    """Return any reservation flag and, for the selected unfinished template, its state."""
    reserved = _calendar_flag(entry, "isReservation")
    kind = entry.get("type")
    course_fields = ("courseId", "courseReservationId")
    has_course_id = any(_has_calendar_id(entry, field) for field in course_fields)
    has_template_id = _has_calendar_id(entry, "templateId")
    is_course = type(kind) is int and kind in PLAN_CALENDAR_TYPES
    is_custom = type(kind) is int and kind == 3
    if (has_template_id and (is_course or has_course_id)) or (is_custom and has_course_id):
        raise SpeedianceError("Speediance returned conflicting course and template identity data.")
    if (_calendar_flag(entry, "isFinish") or is_course
            or ("type" not in entry and any(positive_id(entry.get(field)) is not None for field in course_fields))):
        return reserved is True, None
    legacy_template = ("type" not in entry and positive_id(entry.get("templateId")) is not None
                       and valid_code(entry.get("code")))
    if not (is_custom or legacy_template):
        raise SpeedianceError("Speediance returned an invalid calendar entry type.")

    matches = []
    if "templateId" in entry:
        entry_id = positive_id(entry["templateId"])
        if entry_id is None:
            raise SpeedianceError("Speediance returned an invalid calendar templateId.")
        matches.append(entry_id == template_id)
    if "code" in entry:
        if not valid_code(entry["code"]):
            raise SpeedianceError("Speediance returned an invalid calendar template code.")
        matches.append(entry["code"] == code)
    if reserved is None or not matches or (any(matches) and not all(matches)):
        raise SpeedianceError("Speediance returned missing or conflicting template booking data.")
    return reserved, reserved if all(matches) else None


def checked_month(api: SpeedianceAPI, month: str) -> dict[str, JsonObject]:
    """Validate the entire response before selecting any individual day."""
    days: dict[str, JsonObject] = {}
    for day in api.calendar(month, require_list=True):
        try:
            day_text = day["date"]
            if calendar_date.fromisoformat(day_text).isoformat() != day_text or day_text[:7] != month or day_text in days:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise SpeedianceError("Speediance returned an invalid or duplicate calendar day.") from None
        days[day_text] = day
        entries = day.get("trainingPlanList")
        if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
            raise SpeedianceError("Speediance returned invalid calendar entries.")
    return days


def _booked_template(app: App, date: str, row: TemplateRow) -> bool:
    template_id, code = template_pair(row)
    day = checked_month(app.api, date[:7]).get(date)
    if day is None:
        return False
    states = [_template_booking_state(entry, template_id, code) for entry in day["trainingPlanList"]]
    target_states = [target for _, target in states if target is not None]
    day_flag = _calendar_flag(day, "isReservationDay")
    if day_flag is not None and day_flag != any(reserved for reserved, _ in states):
        raise SpeedianceError("The calendar day and its reservations disagree.")
    if len(target_states) > 1:
        raise SpeedianceError("Speediance returned duplicate template bookings.")
    return target_states == [True]


def reservation_flag(value: object) -> bool:
    if type(value) in (bool, int, str):
        if value in (True, "true", "1"):
            return True
        if value in (False, "false", "0"):
            return False
    raise SpeedianceError("Invalid calendar reservation state.")


def completed_session(row: JsonObject, *, from_history: bool = False) -> bool:
    """Only history can imply a finish, and a reservation alone never does."""
    if positive_id(row.get("trainingId")) is None or reservation_flag(row.get("belongUserHealth", False)):
        return False
    reserved = reservation_flag(row.get("isReservation", False))
    if "isFinish" in row:
        return reservation_flag(row["isFinish"])
    return from_history and not reserved


def booked_course(entry: JsonObject) -> tuple[int, int] | None:
    """Return the course ID and calendar type only for an unambiguous course row."""
    kind, course = entry.get("type"), entry.get("courseId")
    if (type(kind) is int and kind in PLAN_CALENDAR_TYPES and type(course) is int and course > 0
            and not _has_calendar_id(entry, "templateId")):
        return course, kind
    return None


def custom_entry(entry: JsonObject) -> bool:
    """Calendar type 3 denotes a custom workout. Older records can omit the type."""
    return (positive_id(entry.get("type", 3)) == 3
            and not any(_has_calendar_id(entry, field) for field in ("courseId", "courseReservationId")))


def _confirmed_booking(app: App, date: str, row: TemplateRow) -> bool:
    """Require the same ID and code after a change, and an explicit, unique calendar day."""
    ident, code = template_pair(row)
    if template_pair(select_template(app, code)) != (ident, code):
        raise SpeedianceError("Template identity changed during reservation.")
    day = checked_month(app.api, date[:7]).get(date)
    if day is None:
        raise SpeedianceError("Missing or ambiguous target day.")
    found = None
    any_reserved = False
    for entry in day["trainingPlanList"]:
        key, value = positive_id(entry.get("templateId")), entry.get("code")
        reserved = reservation_flag(entry.get("isReservation"))
        any_reserved |= reserved
        if booked_course(entry) is not None:
            if value in (code, str(ident)):
                raise SpeedianceError("A course and template share a calendar code.")
            continue
        if (key is None or not valid_code(value) or value != value.strip() or not value.isprintable()
                or not custom_entry(entry)):
            raise SpeedianceError("Invalid or conflicting calendar identity.")
        if key == ident or value in (code, str(ident)) or (key is not None and str(key) == code):
            if found is not None or (key, value) != (ident, code):
                raise SpeedianceError("Conflicting calendar identities.")
            if reservation_flag(entry.get("isFinish", False)):
                raise SpeedianceError("A completed workout cannot confirm a template reservation.")
            found = reserved
    if "isReservationDay" in day and reservation_flag(day["isReservationDay"]) != any_reserved:
        raise SpeedianceError("The calendar day and its reservations disagree.")
    return found is True


@pin_template_scope
def _reserve_template(
    app: App, date: str, code: str | int, add: bool, *,
    before_write: Callable[[list[TemplateRow]], None] | None = None,
) -> JsonObject:
    date = parse_date(date)
    if before_write is None:
        row = select_template(app, code)
    else:
        rows = template_rows(app, for_creation=True)
        row = select_template(app, code, rows=rows)
        before_write(rows)
    try:
        receipt = app.api.reserve(date, row["code"], int(add))
    except SpeedianceError as exc:
        raise template_write_error(app, exc) from exc
    try:
        if app.coach:
            if receipt is not None and receipt is not True:
                raise SpeedianceError("Unexpected reservation acknowledgement.")
            booked = _confirmed_booking(app, date, row)
        else:
            booked = _booked_template(app, date, row)
    except (SpeedianceError, ToolError) as exc:
        raise ToolError(f"The calendar could not confirm the template change. {CHECK_BEFORE_RETRY}") from exc
    if booked != add:
        raise ToolError(f"The calendar did not show the requested template change. {CHECK_BEFORE_RETRY}")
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


def _change_reservation(app: App, date: str, code: str | int | None, course_code: str | None, add: bool) -> JsonObject:
    if course_code is not None:
        if code is not None or not isinstance(course_code, str) or not course_code.strip():
            raise ToolError("Pass exactly one nonblank selector: `code` or `course_code`.")
        reservation = _reserve_course(app, date, course_code.strip(), add)
    else:
        if code is None or (isinstance(code, str) and not code.strip()):
            raise ToolError("Pass exactly one nonblank selector: `code` or `course_code`.")
        reservation = _reserve_template(app, date, code, add)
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
