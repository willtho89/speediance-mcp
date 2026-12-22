"""Recovery and health: the readiness, sleep and Wellness Monitor data behind the app's Health tab.

Pure functions over the raw payloads from `SpeedianceAPI` — no requests here. Field meanings
were checked against a live account on 2026-09-30:

* physicalCondition: `trainingStatus` is exactly `fatigue / fitness` (81.92 / 96.86 = 0.85), so
  fitness and fatigue are the long- and short-window training loads and the ratio is an
  acute:chronic workload ratio. The band attached to it here is the conventional sports-science
  ACWR band, not a label Speediance shows.
* sleep `dtos[].sleepType`: 1 is the night's total (it equals the sum of 3 + 4 + 5, so it counts
  sleep only, not time awake), 2 awake, 3 REM, 4 core, 5 deep. The split was matched against
  `sleepStandard`, whose ranges are the app's healthy share of each stage. 6 and 7 have always
  read 0 and are left out.
* Wellness Monitor `stress` is heart-rate variability in ms — the app's own label for the tile is
  HRV. Each indicator has two readings with different values and baselines: full-day
  (`monitor/detail`, with the user's own {low, high} band) and overnight (`monitor/index`, the
  7-night trend the phone shows). Never mix the two.
* Muscle `fatigue` is 1 (fresh) to 3 (heavily loaded) and `intensityLevel` how hard the muscle
  was worked. The per-body-part `muscleLoadStatus` code is passed through undecoded: its values
  don't track fatigue consistently enough to name them.
"""

from __future__ import annotations

import datetime as dt
import json
import math

from ..models import JsonObject
from .muscles import BODY_PARTS

SLEEP_STAGES = {2: "awake", 3: "rem", 4: "core", 5: "deep"}
STANDARD_KEYS = {"awake": "awakeList", "rem": "remList", "core": "coreList", "deep": "deepList"}

WELLNESS = (  # (Speediance key, label, unit)
    ("stress", "HRV", "ms"),
    ("restingHeartRate", "Resting heart rate", "bpm"),
    ("bloodOxygen", "Blood oxygen", "%"),
    ("respiratoryRate", "Respiratory rate", "breaths/min"),
    ("skinTemperature", "Skin temperature", "°C"),
)


def _ext(raw: object) -> JsonObject:
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _when(timestamp: int | float | str | None) -> str | None:
    """Epoch seconds -> ISO time in the server's local time zone."""
    if timestamp is None:
        return None
    try:
        return dt.datetime.fromtimestamp(int(timestamp)).isoformat(timespec="minutes")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _number(value: object) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:
        return None


def _num(value: object, digits: int = 1) -> float | None:
    value = _number(value)
    return None if value is None else round(float(value), digits)


def _obj(value: object) -> JsonObject:
    return value if isinstance(value, dict) else {}


def _rows(value: object) -> list[JsonObject]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def load_band(ratio: object) -> str | None:
    """The conventional acute:chronic workload bands."""
    ratio = _number(ratio)
    if ratio is None:
        return None
    if ratio < 0.8:
        return "detraining"
    if ratio <= 1.3:
        return "optimal"
    if ratio <= 1.5:
        return "high"
    return "very high"


def training_status(payload: JsonObject) -> JsonObject | None:
    resp = _obj(_obj(payload).get("physicalConditionResp"))
    if not resp:
        return None
    params = _obj(payload.get("physicalConditionParam"))
    ratio = resp.get("trainingStatus")
    return {
        "date": resp.get("dateStr"),
        "conditionScore": _num(resp.get("physicalConditionScore")),
        "fitness": _num(resp.get("fitness")),
        "fatigue": _num(resp.get("fatigue")),
        "loadRatio": _num(ratio, 2),
        "loadBand": load_band(ratio),
        "trainingStatusScore": _num(params.get("trainingStatusScore")),
        "trainingStatusScoreAvg": _num(params.get("trainingStatusScoreAvg")),
        "sleepScore": _num(params.get("sleepScore")),
        "sleepScoreAvg": _num(params.get("sleepScoreAvg")),
    }


def sleep_night(payload: JsonObject, standard: JsonObject | None = None) -> JsonObject | None:
    """One night. Stage shares are of time in bed (asleep + awake), which is what the
    app's healthy ranges in `sleepStandard` are expressed against."""
    payload = _obj(payload)
    asleep = _number(payload.get("sleep"))
    if asleep is None or asleep <= 0:
        return None
    seconds = {SLEEP_STAGES[stage_id]: elapsed for d in _rows(payload.get("dtos"))
               if type(stage_id := d.get("sleepType")) is int and stage_id in SLEEP_STAGES
               and (elapsed := _number(d.get("sleep"))) is not None and elapsed >= 0}
    in_bed = asleep + seconds.get("awake", 0)
    stages = {}
    for stage in ("deep", "core", "rem", "awake"):
        if stage not in seconds:
            continue
        share = seconds[stage] / in_bed if in_bed else 0.0
        entry: JsonObject = {"minutes": round(seconds[stage] / 60), "share": round(share, 3)}
        bounds = (standard or {}).get(STANDARD_KEYS[stage])
        if isinstance(bounds, list) and len(bounds) == 2 and all(_number(v) is not None for v in bounds):
            entry["normalRange"] = bounds
            entry["inRange"] = bounds[0] <= share <= bounds[1]
        stages[stage] = entry
    return {
        "asleepMinutes": round(asleep / 60),
        "asleep": f"{int(asleep // 3600)}h{int(asleep % 3600 // 60):02d}m",
        "score": payload.get("sleepScore"),
        "start": _when(payload.get("startTimeStamp")),
        "end": _when(payload.get("endTimeStamp")),
        "stages": stages,
    }


def _scale(key: str, value: object) -> float | None:
    """Blood oxygen arrives as a fraction; show it as the percentage the app displays."""
    value = _number(value)
    if key == "bloodOxygen" and value is not None and value <= 1:
        return round(value * 100, 1)
    return _num(value, 2)


def _trend_value(key: str, point: JsonObject) -> float | dict[str, float | None] | None:
    if "val" in point:
        return _scale(key, point["val"])
    low, high = _scale(key, point.get("minVal")), _scale(key, point.get("maxVal"))
    return {"min": low, "max": high} if low is not None or high is not None else None


def wellness(full_day: JsonObject, overnight: JsonObject) -> list[JsonObject]:
    out = []
    for key, label, unit in WELLNESS:
        full = _obj(_obj(full_day).get(key))
        night = _obj(_obj(overnight).get(key))
        entry: JsonObject = {"key": key, "label": label, "unit": unit}
        value = _scale(key, full.get("value"))
        if value is not None:
            ext = _ext(full.get("extData"))
            low, high = _scale(key, ext.get("lowerBound")), _scale(key, ext.get("upperBound"))
            reading: JsonObject = {"value": value, "low": low, "high": high,
                       "baselineReady": ext.get("hasBasicData") in (True, 1), "at": _when(full.get("createTimestamp"))}
            if reading["baselineReady"] and low is not None and high is not None and low <= high:
                reading["status"] = "below" if value < low else "above" if value > high else "normal"
            entry["fullDay"] = reading
        trend = [{"date": str(p.get("date", ""))[:10], "value": trend_value}
                 for p in _rows(night.get("trendList")) if (trend_value := _trend_value(key, p)) is not None]
        if trend:
            ext = _ext(night.get("extData"))
            entry["overnight"] = {"latest": trend[0]["value"], "date": trend[0]["date"],
                                  "baselineReady": ext.get("hasBasicData") in (True, 1),
                                  "missingDays": ext.get("missingDays"), "trend": trend}
        if len(entry) > 3:
            out.append(entry)
    return out


def flags(indicators: list[JsonObject]) -> list[str]:
    """One line per full-day reading outside the user's own baseline."""
    lines = []
    for entry in indicators:
        reading = entry.get("fullDay") or {}
        if reading.get("status") in ("below", "above"):
            lines.append(f"{entry['label']} {reading['value']} {entry['unit']} is {reading['status']} "
                         f"its usual {reading['low']}-{reading['high']}")
    return lines


def muscle_recovery(detail: list[JsonObject], parts: list[JsonObject]) -> list[JsonObject]:
    load_status = {p["trainingPartId2"]: p.get("muscleLoadStatus") for p in _rows(parts)
                   if type(p.get("trainingPartId2")) is int}
    out = []
    for part in _rows(detail):
        part_id = part.get("trainingPartId2")
        if type(part_id) is not int:
            continue
        muscles = []
        for m in _rows(part.get("muscleDetailList")):
            muscles.append({"muscle": m.get("muscleGroupName"), "fatigue": _number(m.get("fatigue")),
                            "intensity": m.get("intensityLevel"), "trained": bool(m.get("isTrained"))})
        out.append({"bodyPart": BODY_PARTS.get(part_id, str(part_id)), "loadStatus": load_status.get(part_id),
                    "muscles": muscles})
    return out


def fatigued(recovery: list[JsonObject]) -> list[str]:
    """Muscles still at the top fatigue level — the ones to go easy on."""
    return [m["muscle"] for part in recovery for m in part["muscles"] if (m.get("fatigue") or 0) >= 3]


BODY_KEYS = (  # (Speediance key, output name, unit)
    ("weight", "weight", None), ("bodyFatPercent", "bodyFatPercent", "%"), ("bmi", "bmi", None),
    ("weightWithOutFat", "leanMass", None), ("ffmi", "ffmi", None), ("vo2max", "vo2max", "ml/kg/min"),
)


def body_metrics(payload: JsonObject) -> JsonObject:
    """Latest body-composition readings. Weights are in the account's weight unit as the app
    stores it — but `weightWithOutFat`'s trend has been seen in a different unit from its
    latest value, so only latest values are reported."""
    out: JsonObject = {}
    for key, name, unit in BODY_KEYS:
        item = _obj(_obj(payload).get(key))
        value = _num(item.get("value"))
        if value is None:
            continue
        out[name] = {"value": value, "at": _when(item.get("createTimestamp"))}
        if unit:
            out[name]["unit"] = unit
    return out


def scores(payload: JsonObject) -> JsonObject:
    payload = _obj(payload)
    out: JsonObject = {}
    for key, name in (("crfScore", "cardioFitness"), ("pfScore", "strengthScore")):
        value = _num(_obj(payload.get(key)).get("value"))
        if value is not None:
            out[name] = value
    body = _obj(payload.get("bodyAge"))
    value = _number(body.get("value"))
    if value is not None:
        actual = _number(_ext(body.get("extData")).get("age"))
        out["bodyAge"] = {"value": _num(value), "actualAge": _num(actual),
                          "youngerBy": _num(actual - value) if actual is not None else None}
    return out


def training_load_today(home: JsonObject) -> JsonObject | None:
    load = _obj(_obj(home).get("trainingLoadResp"))
    if not load:
        return None
    return {"unit": load.get("trainingLoadUnit"), "recommendMin": load.get("recommendMin"),
            "recommendMax": load.get("recommendMax")}
