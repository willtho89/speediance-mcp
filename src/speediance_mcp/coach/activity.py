"""Validate completion evidence before exposing or acting on a training session."""
from __future__ import annotations

from calendar import monthrange
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta, tzinfo

from ..models import JsonObject
from ..speediance.api import SpeedianceAPI
from ..tools import calendar
from ..tools._template_identity import positive_id

DAY = timedelta(days=1)


def _local_time(stamp: datetime, zone: tzinfo) -> datetime:
    if stamp.tzinfo is not None:
        return stamp.astimezone(zone)
    local = stamp.replace(tzinfo=zone)
    # ZoneInfo gives the two folds different offsets in both gaps and repeated hours.
    if local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset():
        raise ValueError("Missing offset for a skipped or repeated local time.")
    return local


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str) or len(value) <= 10:
        raise ValueError("Missing session timestamp.")
    return datetime.fromisoformat(value)


def local_start(value: object, zone: tzinfo) -> datetime:
    return _local_time(_timestamp(value), zone)


def session_times(
    row: JsonObject, zone: tzinfo, now: datetime, *, day: date | None = None,
) -> tuple[datetime | None, datetime | None]:
    """Validate all supplied times. Calendar entries can have a finish flag alone."""
    start = _timestamp(row["startTime"]) if "startTime" in row else None
    end = _timestamp(row["endTime"]) if "endTime" in row else None
    if start and end and (start.tzinfo is None) != (end.tzinfo is None):
        raise ValueError("Inconsistent source session timestamps.")
    start = _local_time(start, zone) if start else None
    end = _local_time(end, zone) if end else None
    cutoff = _local_time(now, zone).astimezone(UTC)
    latest = end.astimezone(UTC) if end else cutoff
    if latest > cutoff:
        raise ValueError("Session has not finished yet.")
    if day is not None and start and start.date() != day:
        raise ValueError("Session started on another local day.")
    # Calendar dates describe starts. Bound even a duration-only record by
    # local midnight and now, including after merging complementary fields.
    earliest = start.astimezone(UTC) if start else None
    if earliest is None and day is not None:
        earliest = datetime.combine(day, time.min, zone).astimezone(UTC)
    if earliest is not None and earliest >= latest:
        raise ValueError("Inconsistent source session timestamps.")
    if "trainingTime" in row:
        seconds = positive_id(row["trainingTime"])
        if not seconds or (earliest is not None and timedelta(seconds=seconds) > latest - earliest):
            raise ValueError("Unconfirmed session duration.")
    return start, end


def buffered_calendar(api: SpeedianceAPI, first: date, last: date) -> dict[date, JsonObject]:
    """Fetch each calendar month touching the interval or either adjacent UTC day once."""
    days: dict[date, JsonObject] = {}
    cursor = first - DAY
    while cursor <= last + DAY:
        rows = calendar.checked_month(api, cursor.strftime("%Y-%m"))
        days.update((date.fromisoformat(text), item) for text, item in rows.items())
        cursor = cursor.replace(day=monthrange(cursor.year, cursor.month)[1]) + DAY
    return days


def _buffered_history(api: SpeedianceAPI, first: date, last: date, zone: tzinfo) -> Iterator[tuple[datetime, JsonObject]]:
    # A timestamp with an offset can fall on a different local date than the feed's date filter.
    for row in api.history(str(first - DAY), str(last + DAY), require_list=True):
        if "belongUserHealth" in row and calendar.reservation_flag(row["belongUserHealth"]):
            continue
        start = _timestamp(row.get("startTime"))
        if start.tzinfo is not None:
            start = start.astimezone(zone)
        yield start, row


def history(api: SpeedianceAPI, first: date, last: date, zone: tzinfo) -> Iterator[tuple[datetime, JsonObject]]:
    dates: dict[int, date] = {}
    for start, row in _buffered_history(api, first, last, zone):
        ident = positive_id(row.get("trainingId"))
        if ident and dates.setdefault(ident, start.date()) != start.date():
            raise ValueError("Conflicting session dates.")
        if first <= start.date() <= last:
            yield start, row


def completed(
    api: SpeedianceAPI, first: date, last: date, zone: tzinfo, now: datetime,
) -> tuple[dict[int, tuple[date, JsonObject]], bool]:
    """Merge a day or month by training ID. A conflict excludes only that ID."""
    sessions: dict[int, tuple[date, JsonObject]] = {}
    evidence: dict[tuple[int, bool], JsonObject] = {}
    rejected: set[int] = set()
    uncertain = False

    def add(day: date, row: JsonObject, *, from_history: bool) -> None:
        nonlocal uncertain
        ident = positive_id(row.get("trainingId"))
        if ident is None:
            return
        if not calendar.completed_session(row, from_history=from_history):
            if ident in sessions:
                uncertain = True
            rejected.add(ident)
            return
        try:
            if ident in rejected:
                raise ValueError
            # Compare categories inside each feed before mapping calendar 3 to history 5.
            previous = evidence.get((ident, from_history), {})
            if any(k in previous and k in row and str(previous[k]) != str(row[k])
                   for k in ("type", "courseId", "courseReservationId", "code", "templateId")):
                raise ValueError
            combined = {**previous, **row}
            evidence[ident, from_history] = combined
            raw = evidence.get((ident, False))
            if raw is not None:
                kind = positive_id(raw.get("type"))
                custom = kind == 3 or positive_id(raw.get("templateId")) is not None
                history_kind = positive_id(evidence.get((ident, True), {}).get("type"))
                if ((custom or history_kind == 5) and not calendar.custom_entry(raw)) or (
                        custom and history_kind is not None and history_kind != 5):
                    raise ValueError
            start, end = session_times(row, zone, now, day=day)
            if ident in sessions:
                previous_day, other = sessions[ident]
                other_start, other_end = session_times(other, zone, now)
                if (previous_day != day or (start and other_start and start.isoformat() != other_start.isoformat())
                        or (end and other_end and end.isoformat() != other_end.isoformat())
                        or any(k in row and k in other and str(row[k]) != str(other[k])
                               for k in ("title", "trainingTime", "templateId"))):
                    raise ValueError
                # A start and end from different feeds must also form one valid interval.
                row = {**other, **row}
                session_times(row, zone, now, day=day)
            sessions[ident] = day, row
        except (ValueError, OverflowError):
            rejected.add(ident)
            uncertain = True

    # Resolve conflicts by ID across the entire response, even for one-day status calls.
    month = first.replace(day=1)
    end = first.replace(day=monthrange(first.year, first.month)[1])
    samples: list[tuple[date, JsonObject, bool]] = []
    for recorded, entry in buffered_calendar(api, first, last).items():
        samples.extend((recorded, row, False) for row in entry["trainingPlanList"])
    samples.extend((stamp.date(), row, True) for stamp, row in _buffered_history(api, month, end, zone))

    def relevant(day: date, row: JsonObject) -> bool:
        if first <= day <= last:
            return True
        if "startTime" not in row:
            return False
        try:
            return first <= local_start(row["startTime"], zone).date() <= last
        except (ValueError, OverflowError):
            return False  # Still reconciled below if another row selected this ID.

    selected = {positive_id(row.get("trainingId")) for day, row, _ in samples if relevant(day, row)}
    for day, row, from_history in samples:
        if positive_id(row.get("trainingId")) in selected:
            add(day, row, from_history=from_history)
    return {i: pair for i, pair in sessions.items() if i not in rejected and first <= pair[0] <= last}, uncertain
