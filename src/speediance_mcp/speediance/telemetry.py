"""Per-cable measurements from list-style sessions and interleaved Free Lift records."""

from __future__ import annotations

from collections.abc import Sequence
from itertools import zip_longest
from typing import Literal, TypedDict

from ..models import JsonObject
from .parsing import kind_of, nonnegative, whole_number

type Side = Literal["left", "right"]


class Rep(TypedDict):
    speedMps: float | None
    watts: float | None
    amplitudeM: float | None


class RepSet(TypedDict):
    setIndex: int
    left: list[Rep]
    right: list[Rep]
    leftCount: int | None
    rightCount: int | None
    bilateralEqualLoad: bool


class RepExercise(TypedDict):
    groupId: int | None
    name: str
    oneRepMax: float | None
    leftOneRepMax: float | None
    rightOneRepMax: float | None
    amplitudeStableScore: float | None
    bilateralBalanceScore: float | None
    forceControlScore: float | None
    sets: list[RepSet]


def _objects(value: object) -> list[JsonObject]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _column(value: object) -> Sequence[object]:
    if isinstance(value, str):
        return value.split(",")
    return value if isinstance(value, list) else []


def _rep(speed: object, watts: object, amplitude: object) -> Rep:
    # Preserve missing positions in a trace. Zero is also used for absent measurements.
    return {"speedMps": nonnegative(speed) or None, "watts": nonnegative(watts) or None,
            "amplitudeM": nonnegative(amplitude) or None}


def _cable(data: JsonObject, side: Side, free: bool) -> tuple[list[Rep], float | None]:
    weights: Sequence[object]
    if free:
        rows = [r for r in _objects(data.get("rawRepList")) if r.get("side") == side]
        rows.sort(key=lambda r: whole_number(r.get("repIndex")) or 0)
        reps = [_rep(r.get("speedMps"), r.get("powerWatt"), r.get("amplitude")) for r in rows]
        # Raw Free Lift weights can be scaled. Only compare within the same set.
        weights = [r.get("weight") for r in rows]
    else:
        columns = [_column(data.get(side + field)) for field in ("RopeSpeeds", "Watts", "Amplitudes")]
        reps = [_rep(speed, watts, amplitude) for speed, watts, amplitude in zip_longest(*columns)]
        weights = _column(data.get(side + "Weights"))
    if not any(any(r.values()) for r in reps):
        return [], None
    loads = {nonnegative(w) for w in weights}
    return reps, loads.pop() if len(loads) == 1 else None


def _sets(action: JsonObject, free: bool) -> list[RepSet]:
    sets: list[RepSet] = []
    completed = 0
    for raw in _objects(action.get("setList" if free else "finishedReps")):
        summary = raw.get("summary") if free else raw
        if not isinstance(summary, dict) or not whole_number(summary.get("finishedCount")):
            continue
        completed += 1
        data = raw if free else raw.get("trainingInfoDetail")
        if not isinstance(data, dict):
            continue
        left, left_load = _cable(data, "left", free)
        right, right_load = _cable(data, "right", free)
        if not left and not right:
            continue
        pinned = summary.get("leftRight", data.get("leftRight")) not in (None, 0, "0")
        unilateral = action.get("isSides" if free else "isLeftRight") in (1, "1")
        equal = bool(left_load) and left_load == right_load
        count_key = "Reps" if free else "Count"
        sets.append({"setIndex": completed, "left": left, "right": right,
                     "leftCount": whole_number(summary.get("left" + count_key)),
                     "rightCount": whole_number(summary.get("right" + count_key)),
                     "bilateralEqualLoad": equal and not pinned and not unilateral})
    return sets


def rep_exercises(payload: object, group_id: int = 0) -> list[RepExercise]:
    """Keep side-local positions. A cable's nth reading cannot identify the opposite cable's nth rep."""
    free = isinstance(payload, dict)
    actions = _objects(payload.get("actionList") if isinstance(payload, dict) else payload)
    result: list[RepExercise] = []
    for action in actions:
        raw_id = action.get("groupId" if free else "actionLibraryGroupId")
        gid = raw_id if type(raw_id) is int else whole_number(raw_id)
        if (group_id and gid != group_id) or kind_of(action) != "reps":
            continue
        sets = _sets(action, free)
        if not sets:
            continue
        name = action.get("actionLibraryName")
        result.append({
            "groupId": gid, "name": name if isinstance(name, str) else "Unnamed exercise",
            "oneRepMax": nonnegative(action.get("oneRepMax")) or None,
            "leftOneRepMax": nonnegative(action.get("leftOneRepMax")) or None,
            "rightOneRepMax": nonnegative(action.get("rightOneRepMax")) or None,
            "amplitudeStableScore": nonnegative(action.get("amplitudeStableScore")),
            "bilateralBalanceScore": nonnegative(action.get("bilateralBalanceScore")),
            "forceControlScore": nonnegative(action.get("forceControlScore")),
            "sets": sets,
        })
    return result
