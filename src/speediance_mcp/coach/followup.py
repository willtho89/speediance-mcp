"""Plan one follow-up per completed training day under the caller's journal lock."""
from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from ..models import JsonObject
from ..speediance.api import SpeedianceAPI
from ..tools import workouts
from ..tools._common import is_health_import
from ..tools._template_identity import positive_id, select_template, template_pair
from ..tools.context import App
from .settings import Jobs
from .tools import schedule_workout

DAY = timedelta(days=1)


def finished(api: SpeedianceAPI, today: date, settings: Jobs) -> tuple[date, int] | None:
    first = today - DAY
    candidates = []
    for row in api.history(str(first), str(today)):
        ident = positive_id(row.get("trainingId"))
        if (not ident or is_health_import(row) or str(row.get("type")) != "5"
                or row.get("title") not in settings.schedule.values()
                or int(row.get("trainingTime") or 0) <= 0 or not row.get("endTime")):
            continue
        start, end = (datetime.fromisoformat(row[k]) for k in ("startTime", "endTime"))
        day = (start.astimezone(ZoneInfo(settings.timezone)) if start.tzinfo else start).date()
        if end > start and first <= day <= today:
            candidates.append((day, ident))
    return max(candidates, default=None)


def entries(api: SpeedianceAPI, day: date, last: date) -> Iterator[tuple[date, list[JsonObject]]]:
    months: dict[str, list[JsonObject]] = {}
    while day <= last:
        month = day.strftime("%Y-%m")
        if month not in months:
            months[month] = api.calendar(month, require_list=True)
        plans = [row.get("trainingPlanList") for row in months[month] if row.get("date") == str(day)]
        if len(plans) != 1 or not isinstance(plans[0], list) or not all(isinstance(p, dict) for p in plans[0]):
            raise ValueError("Incomplete calendar.")
        yield day, plans[0]
        day += DAY


def template_code(rows: list[JsonObject], name: str) -> str | None:
    candidates = [r for r in rows if r.get("name") == name]
    if len(candidates) != 1 or candidates[0].get("isDeprecated") in (True, "1", "true"):
        return None
    code = candidates[0].get("code")
    return code if isinstance(code, str) and re.fullmatch("[a-fA-F0-9]{24}", code) else None


def derive_plan(app: App, settings: Jobs, rows: list[JsonObject]) -> list[JsonObject] | None:
    rule = settings.derive
    if rule is None or app.api.unit != rule.unit:
        return None
    code = template_code(rows, settings.schedule[rule.source])
    if not code:
        return None
    row = select_template(app, code)
    workout = workouts.get_workout(app, code)
    if (positive_id(workout["id"]), workout["code"]) != template_pair(row):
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


def run(app: App, today: date, settings: Jobs, state: JsonObject, save: Callable[[JsonObject], None]) -> str:
    messages = settings.messages

    def mark(status: str, message: str = "") -> str:
        state["status"] = status
        save(state)
        return message

    source = finished(app.api, today, settings)
    if not source or state.get("day", "") >= str(source[0]):
        return ""
    day, ident = source
    target = day + DAY
    while target.weekday() not in settings.schedule:
        target += DAY
    name = settings.schedule[target.weekday()]
    state.update(day=str(day), target=str(target))

    def occupied() -> bool:
        for when, plans in entries(app.api, day + DAY, target):
            if (when == target and plans) or any(p.get("isFinish") not in (1, "1") for p in plans):
                return True
        return False

    _, completed = next(entries(app.api, day, day))
    if any(str(p.get("trainingId")) == str(ident) and p.get("isFinish") not in (1, "1") for p in completed):
        return ""
    if occupied():
        return mark("occupied")
    if workouts._fact_guard(app) or any(row.get("mark") == "avoided" for row in app.memory.marks().values()):
        return mark("review", messages.constraints)
    rows = app.api.templates(require_list=True)
    code = template_code(rows, name)
    rule = settings.derive
    if rule and target.weekday() == rule.target:
        if state.get("copy_uncertain"):
            return mark("review", messages.template.format(name=name))
        names = [name.casefold(), *(a.casefold() for a in rule.aliases)]
        if not code and not state.get("copy_seen") and not any(
                n in (r.get("name") or "").casefold() for r in rows for n in names):
            plan = derive_plan(app, settings, rows)
            if plan:
                if occupied():
                    return mark("occupied")
                state.update(copy_seen=True, copy_uncertain=True)
                mark("creating")
                try:
                    created = workouts.create_workout(app, name, plan)
                    if created.get("verified") is True and created.get("name") == name:
                        fresh = template_code(app.api.templates(require_list=True), name)
                        if fresh and fresh == created.get("code"):
                            code = fresh
                except Exception:
                    code = None
                if code:
                    state["copy_uncertain"] = False
                    mark("created")
        if code:
            state["copy_seen"] = True
    if not code:
        return mark("review", messages.template.format(name=name))
    if occupied():
        return mark("occupied")
    if select_template(app, code)["name"] != name:
        return mark("review", messages.template.format(name=name))
    mark("booking")
    try:
        result = schedule_workout(app, str(target), code)
    except Exception:
        result = {}
    if result.get("verified") is True and result.get("date") == str(target) and result.get("code") == code:
        return mark("booked", messages.booked.format(name=name, date=target))
    return mark("review", messages.unconfirmed.format(date=target))
