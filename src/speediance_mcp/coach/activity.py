"""Validate completion evidence before exposing or acting on a training session."""
from __future__ import annotations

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


def session_times(row: JsonObject, zone: tzinfo, now: datetime) -> tuple[datetime | None, datetime | None]:
    """Validate all supplied times. Calendar entries can have a finish flag alone."""
    start = _timestamp(row["startTime"]) if "startTime" in row else None
    end = _timestamp(row["endTime"]) if "endTime" in row else None
    if start and end and (start.tzinfo is None) != (end.tzinfo is None):
        raise ValueError("Inconsistent source session timestamps.")
    start = _local_time(start, zone) if start else None
    end = _local_time(end, zone) if end else None
    cutoff = _local_time(now, zone).astimezone(UTC)
    if (start and start.astimezone(UTC) >= cutoff) or (end and end.astimezone(UTC) > cutoff):
        raise ValueError("Session has not finished yet.")
    if start and end and start.astimezone(UTC) >= end.astimezone(UTC):
        raise ValueError("Inconsistent source session timestamps.")
    if "trainingTime" in row:
        seconds = positive_id(row["trainingTime"])
        latest_end = end.astimezone(UTC) if end else cutoff
        if not seconds or (start and timedelta(seconds=seconds) > latest_end - start.astimezone(UTC)):
            raise ValueError("Unconfirmed session duration.")
    return start, end


def history(api: SpeedianceAPI, first: date, last: date, zone: tzinfo) -> Iterator[tuple[datetime, JsonObject]]:
    # A timestamp with an offset can fall on a different local date than the feed's date filter.
    for row in api.history(str(first - DAY), str(last + DAY), require_list=True):
        if "belongUserHealth" in row and calendar.reservation_flag(row["belongUserHealth"]):
            continue
        start = _timestamp(row.get("startTime"))
        if start.tzinfo is not None:
            start = start.astimezone(zone)
        if first <= start.date() <= last:
            yield start, row


def completed(
    api: SpeedianceAPI, first: date, last: date, zone: tzinfo, now: datetime,
) -> tuple[dict[int, tuple[date, JsonObject]], bool]:
    """Merge a day or month by training ID. A conflict excludes only that ID."""
    sessions: dict[int, tuple[date, JsonObject]] = {}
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
            start, end = session_times(row, zone, now)
            if day > now.date() or (start and start.date() != day) or ident in rejected:
                raise ValueError
            if not start and end:
                # The calendar day is the start day. Overnight sessions may end later.
                earliest = datetime.combine(day, time.min, zone).astimezone(UTC)
                duration = timedelta(seconds=positive_id(row.get("trainingTime")) or 0)
                if end.date() < day or end.astimezone(UTC) - duration < earliest:
                    raise ValueError
            if ident in sessions:
                previous_day, other = sessions[ident]
                other_start, other_end = session_times(other, zone, now)
                if (previous_day != day or (start and other_start and start.isoformat() != other_start.isoformat())
                        or (end and other_end and end.isoformat() != other_end.isoformat())
                        or any(k in row and k in other and str(row[k]) != str(other[k]) for k in ("title", "trainingTime"))):
                    raise ValueError
                # A start and end from different feeds must also form one valid interval.
                row = {**other, **row}
                session_times(row, zone, now)
            sessions[ident] = day, row
        except (ValueError, OverflowError):
            rejected.add(ident)
            uncertain = True

    for text, entry in calendar.checked_month(api, first.strftime("%Y-%m")).items():
        day = date.fromisoformat(text)
        if first <= day <= last:
            for plan in entry["trainingPlanList"]:
                add(day, plan, from_history=False)
    for stamp, record in history(api, first, last, zone):
        add(stamp.date(), record, from_history=True)
    for ident in rejected:
        sessions.pop(ident, None)
    return sessions, uncertain
