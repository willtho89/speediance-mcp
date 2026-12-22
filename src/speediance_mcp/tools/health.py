from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from functools import partial
from typing import Annotated, Literal, TypedDict

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from ..models import JsonObject
from ..speediance import health
from ..speediance.client import AuthExpired, SpeedianceError
from ..speediance.parsing import nonnegative, whole_number
from ._common import parse_date
from .coaching import strength_movements
from .context import App

MAX_TREND_DAYS = 14


def _feed[T](feeds: dict[str, str], name: str, fetch: Callable[[], T], empty: T) -> T:
    """Fetch one upstream feed and record whether it answered. A failed feed must read as
    'we are blind', never as 'no data' — an expired login still raises so the user is told."""
    try:
        data = fetch()
    except AuthExpired:
        raise
    except SpeedianceError:
        feeds[name] = "error"
        return empty
    if data is not None and not isinstance(data, type(empty)):
        feeds[name] = "error"
        return empty
    feeds[name] = "ok" if data else "empty"
    return data or empty


def _recovery_block(app: App, date: str | None = None) -> JsonObject:
    api = app.api
    day = date or api.today().isoformat()
    feeds: dict[str, str] = {}
    status = health.training_status(_feed(feeds, "trainingStatus", partial(api.physical_condition, day), {}))
    standard: JsonObject = _feed(feeds, "sleepStandard", api.sleep_standard, {})
    night = health.sleep_night(_feed(feeds, "sleep", partial(api.sleep, day), {}), standard)
    indicators = health.wellness(_feed(feeds, "wellnessFullDay", api.wellness_full_day, {}),
                                 _feed(feeds, "wellnessOvernight", api.wellness_overnight, {}))
    muscles = health.muscle_recovery(_feed(feeds, "muscleFatigue", api.muscle_fatigue, []),
                                     _feed(feeds, "partFatigue", api.part_fatigue, []))
    load = health.training_load_today(_feed(feeds, "homeIndicators", api.home_indicators, {}))
    out = {
        "date": day,
        "trainingStatus": status,
        "sleep": night,
        "wellnessMonitor": indicators,
        "outOfBaseline": health.flags(indicators),
        "muscleRecovery": muscles,
        "fatiguedMuscles": health.fatigued(muscles),
        "trainingLoadTarget": load,
        "feeds": feeds,
    }
    failed = [name for name, state in feeds.items() if state == "error"]
    if failed:
        out["dataWarning"] = (f"Could not read {', '.join(failed)} from Speediance — treat those parts as "
                              "unknown, not as normal.")
    return out


def get_recovery(app: App, date: str = "") -> JsonObject:
    """Readiness for one day (default today): how recovered the user is before training.

    - trainingStatus: Speediance's physical-condition model. fitness = long-window load, fatigue =
      short-window load, loadRatio = fatigue/fitness (an acute:chronic workload ratio) with the
      conventional band (<0.8 detraining, 0.8-1.3 optimal, 1.3-1.5 high, >1.5 very high).
      conditionScore is the app's readiness score; trainingStatusScore and sleepScore come with the
      user's own averages to compare against.
    - sleep: the night that ENDED on `date` — time asleep, score, and deep/core/REM/awake minutes with
      each stage's share against the app's healthy range.
    - wellnessMonitor: HRV, resting heart rate, blood oxygen, respiratory rate and skin temperature.
      fullDay carries the user's OWN baseline band and a below/normal/above status; overnight carries
      the 7-night trend. Name which window you quote and never mix them. Judge values against the
      user's own band, never population norms. outOfBaseline lists the full-day readings outside it.
    - muscleRecovery: per body part and muscle, fatigue 1 (fresh) to 3 (heavily loaded) from recent
      training. fatiguedMuscles lists the ones at 3 — avoid loading them hard today.
    - feeds: which upstream feeds answered. "error" means we could not see that data (say so);
      "empty" means Speediance holds none (usually no wearable synced).
    Wellness Monitor and muscle fatigue are always the latest reading, whatever `date` is."""
    day = parse_date(date) if date else None
    return _recovery_block(app, day)


def get_readiness_trend(app: App, days: int = 7) -> JsonObject:
    """Day-by-day trainingStatus and sleep for the last `days` days (max 14), oldest first — for
    questions like "how has my recovery been this week?" or spotting a run of poor sleep before a
    hard block. One request per day per feed, so keep the window short."""
    days = max(1, min(int(days), MAX_TREND_DAYS))
    api = app.api
    today = api.today()
    rows = []
    for offset in range(days - 1, -1, -1):
        day = (today - dt.timedelta(days=offset)).isoformat()
        feeds: dict[str, str] = {}
        status = health.training_status(_feed(feeds, "trainingStatus", partial(api.physical_condition, day), {}))
        night = health.sleep_night(_feed(feeds, "sleep", partial(api.sleep, day), {}))
        rows.append({
            "date": day,
            "conditionScore": status and status["conditionScore"],
            "fitness": status and status["fitness"],
            "fatigue": status and status["fatigue"],
            "loadRatio": status and status["loadRatio"],
            "loadBand": status and status["loadBand"],
            "sleepAsleep": night and night["asleep"],
            "sleepScore": night and night["score"],
            "deepMinutes": night and night["stages"].get("deep", {}).get("minutes"),
            **({"feedErrors": [k for k, v in feeds.items() if v == "error"]}
               if "error" in feeds.values() else {}),
        })
    return {"days": days, "trend": rows,
            "note": "sleep on a date is the night that ended that morning. null = no data for that day."}


def get_body_metrics(app: App) -> JsonObject:
    """Latest body composition (weight, body fat %, BMI, lean mass, FFMI, VO2max where the phone
    synced them) and the app's scores: cardioFitness (CRF), strengthScore, and bodyAge against the
    user's actual age. A missing score means it hasn't been calculated — not that it is low."""
    feeds: dict[str, str] = {}
    body = health.body_metrics(_feed(feeds, "bodyMetrics", app.api.body_metrics, {}))
    scores = health.scores(_feed(feeds, "scores", app.api.health_scores, {}))
    return {"displayUnit": app.api.unit, "body": body, "scores": scores, "feeds": feeds}


class LoadDay(TypedDict):
    date: str
    load: float | None
    unit: str | None
    trainingCount: int | None
    recommendMin: float | None
    recommendMax: float | None
    status: Literal["below", "within", "above"] | None


class LoadTrend(TypedDict):
    daysWithData: int
    days: list[LoadDay]


def _text(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _load_day(date: str, row: JsonObject) -> LoadDay:
    load = nonnegative(row.get("trainingLoadValue"))
    low = nonnegative(row.get("recommendMin"))
    high = nonnegative(row.get("recommendMax"))
    status: Literal["below", "within", "above"] | None = None
    if load is not None and low is not None and high is not None and low <= high and high > 0:
        status = "below" if load < low else "above" if load > high else "within"
    return {"date": date, "load": load, "unit": _text(row.get("trainingLoadUnit")),
            "trainingCount": whole_number(row.get("trainingCount")), "recommendMin": low,
            "recommendMax": high, "status": status}


def get_training_load_trend(
    app: App, days: Annotated[int, Field(strict=True, ge=1, le=90)] = 28,
) -> LoadTrend:
    """Daily training load through today (1 to 90 days), oldest first. Compare each value
    with Speediance's recommended range for that day. A missing load is unknown, even when
    adjacent dates have data. Check each day's unit before comparing values."""
    if type(days) is not int or not 1 <= days <= 90:
        raise ToolError("days must be a whole number between 1 and 90.")
    today = app.api.today()
    dates = [(today - dt.timedelta(days=i)).isoformat() for i in reversed(range(days))]
    rows = app.api.training_load(dates[0], dates[-1])
    by_date = {r["dateStr"]: r for r in rows if isinstance(r.get("dateStr"), str) and r["dateStr"] in dates}
    if rows and not by_date:
        raise SpeedianceError("Speediance returned no training load dates in the requested range.")
    trend = [_load_day(day, by_date.get(day, {})) for day in dates]
    return {"daysWithData": sum(day["load"] is not None for day in trend), "days": trend}


class RegionScore(TypedDict):
    score: float | None
    actionName: str | None
    oneRepMax: float | None
    estimated1RM: float | None


class StrengthAssessment(TypedDict):
    displayUnit: str
    totalScore: float | None
    scoreUpdateTime: str | None
    upperLowerImbalance: bool | None
    weakSide: str | None
    regions: dict[str, RegionScore]
    sessionsScanned: int


def get_strength_assessment(app: App, compare_recent: bool = False) -> StrengthAssessment:
    """Speediance's current strength scores and reported oneRepMax by region. Set compare_recent
    to also show estimated1RM from the best set (Epley) in up to 10 recent weighted sessions
    over 90 days. Only uniquely matching exercise names get an estimate. Assessment dates may differ."""
    data = app.api.strength_score()
    regions: dict[str, RegionScore] = {}
    for key in ("chest", "legs", "back", "shoulder"):
        region = data.get(key)
        if not isinstance(region, dict) or not region:
            continue
        score = nonnegative(region.get("score"))
        maximum = nonnegative(region.get("oneRepMax")) or None
        name = _text(region.get("actionName"))
        if score is not None or maximum is not None or name:
            regions[key] = {"score": score, "actionName": name, "oneRepMax": maximum, "estimated1RM": None}

    scanned = 0
    if compare_recent and any(r["actionName"] for r in regions.values()):
        movements, scanned = strength_movements(app, days=90)
        for entry in regions.values():
            if name := entry["actionName"]:
                matches = [m for m in movements if m["name"].strip().casefold() == name.casefold()]
                if len(matches) == 1:
                    entry["estimated1RM"] = matches[0]["estimated1RM"]
    imbalance = data.get("upperLowerImbalance")
    return {"displayUnit": app.api.unit, "totalScore": nonnegative(data.get("totalScore")),
            "scoreUpdateTime": _text(data.get("scoreUpdateTime")),
            "upperLowerImbalance": imbalance if isinstance(imbalance, bool) else None,
            "weakSide": _text(data.get("weakSide")), "regions": regions, "sessionsScanned": scanned}
