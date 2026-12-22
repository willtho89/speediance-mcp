"""Compare only consistent sets from comparable machine sessions."""
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from math import isfinite
from zoneinfo import ZoneInfo

from ..models import JsonObject
from ..speediance.routes import MANUAL_TYPE
from ..tools._common import session_exercises
from ..tools.calendar import completed_session
from ..tools.context import App
from .followup import session_times
from .settings import Jobs, Messages

type Movement = tuple[float, tuple[int | None, ...], tuple[int, ...], str]
type Session = tuple[str, str, dict[int, Movement]]


def comparable(detail: JsonObject) -> dict[int, Movement]:
    results: dict[int, Movement] = {}
    seen: set[int] = set()
    for exercise in detail.get("exercises") or []:
        group = exercise.get("groupId")
        if type(group) is not int or group <= 0 or exercise.get("kind") != "reps":
            continue
        if group in seen:
            results.pop(group, None)
            continue
        seen.add(group)
        sets = exercise.get("setLog") or []
        if exercise.get("skippedSets") not in (0, None) or not 2 <= len(sets) <= 5:
            continue
        weights, reps, sides = [], [], []
        for entry in sets:
            weight, count, side = entry.get("weight"), entry.get("reps"), entry.get("side")
            if (type(weight) not in (int, float) or not isfinite(weight) or weight <= 0
                    or type(count) is not int or not 1 <= count <= 25 or side not in (None, 1, 2)):
                break
            weights.append(round(weight, 1))
            reps.append(count)
            sides.append(side)
        else:
            if len(set(weights)) == 1:
                raw = re.sub(r"[^\w ()/+-]", " ", str(exercise.get("name") or ""))
                results[group] = weights[0], tuple(sides), tuple(reps), " ".join(raw.split())[:65].strip()
    return results


def suggestion(current: Session, previous: Session, messages: Messages) -> tuple[float, str] | None:
    route, unit, cur = current
    if not route or unit not in ("kg", "lb") or current[:2] != previous[:2]:
        return None
    old = previous[2]
    findings = []
    for group in cur.keys() & old.keys():
        weight, sides, reps, name = cur[group]
        if not name or (weight, sides) != old[group][:2]:
            continue
        prior = old[group][2]
        load = f"{weight:g} {unit}" + (messages.per_side if any(sides) else "")
        change = sum(prior) - sum(reps)
        if change >= 3 and change / sum(prior) >= 0.2:
            message, priority = messages.decrease, 2 + change / sum(prior)
        elif min(reps) >= 12 and min(prior) >= 12:
            message, priority = messages.steady, 1 + min(reps) / 100
        else:
            continue
        findings.append((priority, message.format(name=name, load=load, now=sum(reps), before=sum(prior), sets=len(reps))))
    return max(findings, default=None)


def review(app: App, now: datetime, settings: Jobs, state: JsonObject | None) -> tuple[JsonObject, str]:
    zone = ZoneInfo(settings.timezone)
    today = now.date()
    sessions: dict[int, tuple[datetime, JsonObject]] = {}
    for record in app.api.history(str(today - timedelta(days=35)), str(today), require_list=True):
        if not completed_session(record, from_history=True) or str(record.get("type")) == str(MANUAL_TYPE):
            continue
        try:
            ident = int(record["trainingId"])
            stamp, _ = session_times(record, zone, now)
        except (ValueError, KeyError, TypeError, OverflowError):
            continue
        if stamp is None:
            continue
        stamp = stamp.astimezone(UTC)
        if ident > 0 and (ident not in sessions or stamp > sessions[ident][0]):
            sessions[ident] = stamp, record
    updated: JsonObject = {"schema": 1, "seen": sorted(sessions)}
    if state is None:
        return updated, ""
    if state.get("schema") != 1 or not isinstance(state.get("seen"), list):
        raise ValueError("Invalid watch state.")
    cache: dict[int, Session] = {}

    def fetch(ident: int) -> Session:
        if ident not in cache:
            route, payload = app.api.session_payload(sessions[ident][1])
            parsed = session_exercises(app, route, payload, ident)
            movements = {} if parsed.get("warnings") else comparable({"exercises": parsed["exercises"]})
            cache[ident] = route, app.api.unit, movements
        return cache[ident]

    ordered = sorted(((s[0], key) for key, s in sessions.items()), reverse=True)
    findings = []
    for index, (stamp, ident) in enumerate(ordered[:8]):
        if ident in state["seen"] or not today - timedelta(days=1) <= stamp.astimezone(zone).date() <= today:
            continue
        current = fetch(ident)
        if not current[2]:
            continue
        for older, key in ordered[index + 1:index + 8]:
            if older >= stamp:
                continue
            previous = fetch(key)
            if current[0] == previous[0] and current[2].keys() & previous[2].keys():
                match = suggestion(current, previous, settings.messages)
                if match:
                    findings.append(match)
                break
    return updated, max(findings)[1] if findings else ""
