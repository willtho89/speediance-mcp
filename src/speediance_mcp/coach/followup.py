"""Plan one follow-up per completed training day under the caller's journal lock."""
from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from datetime import date, datetime, timedelta
from typing import NamedTuple
from zoneinfo import ZoneInfo

from mcp.server.mcpserver.exceptions import ToolError

from ..models import JsonObject
from ..speediance.api import SpeedianceAPI
from ..speediance.client import SpeedianceError
from ..tools import calendar, workouts
from ..tools._template_identity import TemplateRow, positive_id, select_template, template_pair, template_rows
from ..tools.context import App
from .activity import _local_time, local_start, session_times
from .activity import history as read_history
from .settings import Derive, Jobs

DAY = timedelta(days=1)


class Source(NamedTuple):
    day: date
    ident: int
    title: str
    start: str
    end: str
    duration: int
    template_id: int | None


def finished(records: list[tuple[datetime, JsonObject]], settings: Jobs, now: datetime) -> Source | None:
    candidates = []
    for _, row in records:
        ident = positive_id(row.get("trainingId"))
        if str(row.get("type")) != "5" or row.get("title") not in settings.schedule.values():
            continue
        if not calendar.completed_session(row, from_history=True):
            return None
        duration = positive_id(row.get("trainingTime"))
        start, end = session_times(row, ZoneInfo(settings.timezone), now)
        if not (ident and duration and start and end):
            raise ValueError("Incomplete source session.")
        template_id = positive_id(row.get("templateId"))
        if "templateId" in row and template_id is None:
            return None
        candidates.append(Source(start.date(), ident, row["title"], start.isoformat(), end.isoformat(), duration, template_id))
    if len({s.ident for s in candidates}) != len(candidates):
        raise ValueError("Ambiguous source history.")
    return max(candidates, default=None)


def entries(api: SpeedianceAPI, source: Source, last: date, zone: ZoneInfo) -> Iterator[tuple[date, list[JsonObject]]]:
    # Like the history feed, a UTC calendar can file a local start one day
    # either side of the window. Load those months without requiring padding days.
    day = source.day - DAY
    months: dict[str, dict[str, JsonObject]] = {}
    while day <= last + DAY:
        month = day.strftime("%Y-%m")
        if month not in months:
            months[month] = calendar.checked_month(api, month)
            for text, entry in months[month].items():
                recorded = date.fromisoformat(text)
                for plan in entry["trainingPlanList"]:
                    if recorded != source.day and positive_id(plan.get("trainingId")) == source.ident:
                        raise ValueError("Calendar and history disagree on the source training day.")
                    # A different workout can occupy a local day even if filed under a UTC date.
                    if "startTime" in plan:
                        local = local_start(plan["startTime"], zone).date()
                        if local != recorded and (source.day <= recorded <= last or source.day <= local <= last):
                            raise ValueError("Calendar start conflicts with the local training day.")
        if not source.day <= day <= last:
            day += DAY
            continue
        row = months[month].get(str(day))
        if row is None:
            raise ValueError("Incomplete calendar.")
        plans = row["trainingPlanList"]
        if "isReservationDay" in row and calendar.reservation_flag(row["isReservationDay"]) and not plans:
            raise ValueError("Calendar day indicates a reservation but gives no plans.")
        yield day, plans
        day += DAY


def _named_pair(rows: list[TemplateRow], name: str) -> tuple[int, str] | None:
    candidates = [r for r in rows if (r["name"] or "").strip().casefold() == name.strip().casefold()]
    if len(candidates) != 1 or candidates[0]["name"] != name:
        return None
    row = candidates[0]
    if "isDeprecated" in row:
        value = row["isDeprecated"]
        if type(value) not in (int, bool, str) or value not in (False, "0", "false"):
            return None
    return template_pair(row) if re.fullmatch("[a-fA-F0-9]{24}", row["code"]) else None


def derive_plan(app: App, settings: Jobs, rows: list[TemplateRow]) -> list[JsonObject] | None:
    rule = settings.derive
    if rule is None or app.api.unit != rule.unit:
        return None
    pair = _named_pair(rows, settings.schedule[rule.source])
    if not pair:
        return None
    fresh = template_rows(app, for_creation=True)
    if _named_pair(fresh, settings.schedule[rule.source]) != pair:
        return None
    return _copy_plan(app, rule, fresh, pair)


def _copy_plan(app: App, rule: Derive, rows: list[TemplateRow], pair: tuple[int, str]) -> list[JsonObject] | None:
    try:
        workout = workouts._read_workout(app, select_template(app, pair[1], rows=rows), for_copy=True)
    except (ToolError, ValueError):
        return None
    if (positive_id(workout["id"]), workout["code"]) != pair:
        return None
    original = workout["exercises"]
    if [(e["groupId"], len(e["sets"])) for e in original] != rule.expected:
        return None
    by_id = {e["groupId"]: e for e in original}
    plan = []
    for group, count in rule.desired:
        exercise = by_id[group]
        sets = exercise["sets"]
        if (exercise.get("rm_preset") or exercise.get("presetId") not in (None, -1, "-1")
                or any(exercise.get(key) != ",".join(["1"] * len(sets))
                       for key in ("sportMode", "selectCompletionMethod"))):
            return None
        plan.append({"group_id": group, "actionLibraryId": exercise["actionLibraryId"],
                     "sets": sets[:count] + [sets[-1].copy() for _ in range(count - len(sets))]})
    resolved = workouts._resolve_specs(app, plan)
    if any(s["variantId"] != positive_id(by_id[s["groupId"]]["actionLibraryId"]) for s in resolved):
        return None
    return plan


class _Occupied(Exception):
    pass


def write_blocked(state: JsonObject, save: Callable[[JsonObject], None]) -> bool:
    """Keep the outstanding write independent of the current progress status."""
    if state.get("pending_write") is not None:
        return True
    status = state.get("status")
    if status in ("creating", "booking") or ("pending_write" not in state and (
            status in ("created", "review") or state.get("copy_uncertain"))):
        # Older review records did not distinguish an unconfirmed POST from a read-only stop.
        operation = {"creating": "create", "created": "create", "booking": "book"}.get(str(status), "legacy")
        state["pending_write"] = {"operation": operation, "day": state["day"], "target": state.get("target")}
        state["write_through"] = state.get("target") or str(date.fromisoformat(state["day"]) + 7 * DAY)
        if operation == "create" or state.get("copy_uncertain"):
            state["copy_seen"] = True
        save(state)
        return True
    return False


def run(app: App, now: datetime, settings: Jobs, state: JsonObject, save: Callable[[JsonObject], None]) -> str:
    messages = settings.messages
    if write_blocked(state, save):
        return ""

    def mark(status: str, message: str = "") -> str:
        state.setdefault("pending_write", None)
        state["status"] = status
        save(state)
        return message

    zone = ZoneInfo(settings.timezone)
    try:
        now = _local_time(now, zone)
        today = now.date()
        history = list(read_history(app.api, today - DAY, today, zone))
        source = finished(history, settings, now)
    except (SpeedianceError, ValueError, OverflowError):
        return ""
    if not source or state.get("day", "") >= str(source.day):
        return ""
    day, ident = source.day, source.ident
    target = day + DAY
    while target.weekday() not in settings.schedule:
        target += DAY
    if state.get("write_through", "") >= str(target):
        return ""
    name = settings.schedule[target.weekday()]
    state.update(day=str(day), target=str(target))
    source_ids = {source.template_id} if source.template_id is not None else set()
    source_codes: set[str] = set()
    copy_source: tuple[int, str] | None = None

    def begin_write(operation: str, status: str, **identity: int | str) -> None:
        if occupied():
            raise _Occupied
        if constrained():
            raise ToolError("Training constraints changed before the scheduled write.")
        if operation == "create":
            state["copy_seen"] = True
        state["write_through"] = str(target)
        state["pending_write"] = {"operation": operation, "day": str(day), "target": str(target),
                                  "name": name, **identity}
        mark(status)

    def constrained() -> bool:
        return bool(workouts._fact_guard(app)) or any(row.get("mark") == "avoided" for row in app.memory.marks().values())

    def occupied() -> bool:
        # The source can disappear or be reclassified between the two writes.
        try:
            for when, plans in entries(app.api, source, target, zone):
                if when == day:
                    matching = [p for p in plans if positive_id(p.get("trainingId")) == ident]
                    if len(matching) > 1:
                        return True
                    for row in matching:
                        start, end = session_times(row, zone, now, day=day)
                        if "templateId" in row:
                            template_id = positive_id(row["templateId"])
                            if template_id is None:
                                return True
                            source_ids.add(template_id)
                        if "code" in row:
                            if not isinstance(row["code"], str) or not row["code"].strip():
                                return True
                            source_codes.add(row["code"])
                        if (not calendar.completed_session(row) or not calendar.custom_entry(row)
                                or (start and start.isoformat() != source.start)
                                or (end and end.isoformat() != source.end)
                                or ("trainingTime" in row and positive_id(row["trainingTime"]) != source.duration)
                                or row.get("title", source.title) != source.title):
                            return True
                elif plans:
                    return True
            if len(source_ids) > 1 or len(source_codes) > 1:
                return True
            if copy_source and (source_ids - {copy_source[0]} or source_codes - {copy_source[1]}):
                return True
            # Future reservations can be present in history alone. A later entry
            # blocks the whole interval and can never become the source here.
            fresh = list(read_history(app.api, today - DAY, target, zone))
            if any(start.date() > day for start, _ in fresh):
                return True
            return (finished(fresh, settings, now) != source
                    or sum(positive_id(r.get("trainingId")) == ident for _, r in fresh) != 1)
        except (SpeedianceError, ValueError, OverflowError):
            return True

    if any(day < start.date() <= target for start, _ in history) or occupied():
        return mark("occupied")
    if constrained():
        return mark("review", messages.constraints)
    rows = template_rows(app, for_creation=True)
    pair = _named_pair(rows, name)
    copied: JsonObject | None = None
    rule = settings.derive
    review_template = messages.template.format(name=name)
    if rule and target.weekday() == rule.target:
        names = [name.strip().casefold(), *(a.strip().casefold() for a in rule.aliases)]

        def conflicts(inventory: list[TemplateRow]) -> bool:
            return any(not (r["name"] or "").strip() or any(n in (r["name"] or "").casefold() for n in names)
                       for r in inventory)

        source_name = settings.schedule[rule.source]
        expected_source = _named_pair(rows, source_name)

        def before_create(baseline: list[TemplateRow], body: JsonObject) -> None:
            nonlocal copied
            if expected_source is None or _named_pair(baseline, source_name) != expected_source:
                raise ToolError("The source template changed before creation.")
            if conflicts(baseline):
                raise ToolError("The target name or an alias is no longer absent from the template list.")
            if app.api.unit != rule.unit or _copy_plan(app, rule, baseline, expected_source) != plan:
                raise ToolError("The source prescription changed before creation.")
            copied = body
            begin_write("create", "creating")

        if pair is None and name == name.strip() and not state.get("copy_seen") and not conflicts(rows):
            if source.title == source_name:
                copy_source = expected_source
            plan = derive_plan(app, settings, rows)
            if plan:
                try:
                    created = workouts._create_workout(app, name, plan, before_write=before_create)
                    if created.get("verified") is True and created.get("name") == name:
                        inventory = template_rows(app, for_creation=True)
                        fresh = _named_pair(inventory, name)
                        if fresh and fresh == (positive_id(created.get("id")), created.get("code")):
                            row = select_template(app, fresh[1], rows=inventory)
                            workouts._check_preserved_exercise_count(row, len(plan))
                            pair = fresh
                except _Occupied:
                    return mark("occupied")
                except Exception:
                    return mark("review", review_template)
        if pair:
            state["copy_seen"] = True
    if not pair:
        return mark("review", review_template)
    expected = pair
    code = expected[1]

    def before_booking(inventory: list[TemplateRow]) -> None:
        if _named_pair(inventory, name) != expected or any(not (r["name"] or "").strip() for r in inventory):
            raise ToolError("The scheduled template name or identity changed.")
        if copied is not None:
            row = select_template(app, code, rows=inventory)
            if not workouts._verified(app, copied, row)["verified"]:
                raise ToolError("The newly created template changed before booking.")
            state["pending_write"] = None
            mark("created")
        begin_write("book", "booking", id=expected[0], code=code)

    try:
        result = calendar._reserve_template(app, str(target), code, True, before_write=before_booking)
    except _Occupied:
        return mark("occupied")
    except Exception:
        pending = state.get("pending_write")
        return mark("review", messages.unconfirmed.format(date=target) if pending and pending.get("operation") == "book"
                    else review_template)
    if result.get("date") == str(target) and result.get("code") == code:
        state["pending_write"] = None
        return mark("booked", messages.booked.format(name=name, date=target))
    return mark("review", messages.unconfirmed.format(date=target))
