"""Build, read back and verify custom-template bodies (spec §8.3). Pure.

New direct loads use Customize (-1); new RM movements use a supported positive preset and store the
per-set targets in counterweight2. Unchanged movements retain their stored prescription. On kg
accounts wire_body scales non-positive preset weights/capacity and totalCapacity once; read-back
is in display units. New direct kg loads are in half steps below 10 kg and whole steps through 100.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from decimal import Decimal
from typing import NotRequired, TypedDict

from ..models import ExerciseKind, JsonObject

KG_LB_SCALE = 2.2
MAX_WEIGHT = 1000.0
# A kg template load moves in 0.5 kg steps below 10 kg and whole kg from 10 kg, up to the machine's
# 100 kg. Verified live 2026-10-05: 7.5, 8.5 and 9.5 were stored as 7.50, 8.50 and 9.50, while 12.5,
# 20.5, 22.5, 30.5 and 54.5 were cut to whole kg. App-authored templates hold the same half kilos,
# and the machine runs them: an 8.50 template ran 8.5 on every set across four sessions.
MAX_KG = 100
HALF_KG_BELOW = 10
FLOAT_DRIFT = 1e-9
# templatePresetId for every written movement. -1 is the app's "Customize" mode (confirmed on the
# machine, 2026-09-30): the machine runs the stored per-set weights. A positive id is one of the
# app's presets, where the load comes from the preset and the user's 1RM instead; the machine
# ignored the stored weights at preset 1 (pookey's coach client, 2026-08-14). Every movement of an
# app-authored template is -1. The dynamic-weight mode (sportMode) applies under any preset.
CUSTOMIZE_PRESET = -1
# Preset names, from the `templatePresetList` Speediance attaches to every template movement
# (read live 2026-09-30). -1 is not in that list; its name is from the machine.
PRESET_NAMES = {-1: "Customize", 1: "Gain Muscle", 3: "Stamina", 5: "Strength"}
# Per-set sportMode codes, as the machine's edit screen writes them (verified live 2026-09-30:
# Standard / Chain / Eccentric on sets 1-3 stored "1,2,3"). The overload amount of a chain or
# eccentric set is not stored anywhere: the user dials it in on the machine.
SET_MODES = {"standard": 1, "chain": 2, "eccentric": 3}
MODE_NAMES = {code: name for name, code in SET_MODES.items()}
# (Preset ID, rep bounds, RM bounds) from the app's templatePresetList. Order breaks ties.
RM_PRESETS = {
    "gain_muscle": (1, (8, 12), (9, 13)),
    "strength": (5, (2, 8), (4, 9)),
    "stamina": (3, (13, 20), (15, 20)),
}
RM_PRESET_IDS = {pid for pid, _, _ in RM_PRESETS.values()}
RM_PLACEHOLDER_WEIGHT = 3.5
ACTION_WRITE_FIELDS = (
    "groupId", "actionLibraryId", "templatePresetId", "setsAndReps", "breakTime", "breakTime2",
    "sportMode", "leftRight", "selectCompletionMethod", "completionMethod", "countType",
    "weights", "counterweight2", "counterweight", "level", "capacity",
)


class RepTargets(TypedDict, total=False):
    reps: int
    rm: int


class PrescribedSet(RepTargets):
    rest: int
    side: int | None
    mode: int
    weight: NotRequired[float]
    seconds: NotRequired[int]
    level: NotRequired[int | None]


class WorkoutMovement(TypedDict):
    groupId: int
    name: str
    kind: ExerciseKind
    unilateral: bool
    variantId: NotRequired[int]
    sets: NotRequired[list[PrescribedSet]]
    rmPreset: NotRequired[int | None]
    selectCompletionMethod: NotRequired[str | None]
    sportMode: NotRequired[str]
    storedAction: NotRequired[JsonObject]


def _optional_int(value: float | str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


def _int(value: float | str | None, default: int = 0) -> int:
    result = _optional_int(value)
    return default if result is None else result


def _float(value: float | str | None) -> float | None:
    if value is None:
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _csv(value: object) -> list[str]:
    text = str(value if value is not None else "").strip()
    return [part.strip() for part in text.split(",")] if text else []


def _weight(raw: JsonObject, number: int, *, unit: str | None = None, matching: bool = False) -> float:
    """A reps set's weight: int/float or a plain numeric string, finite, 0-1000, at most one
    decimal place. Anything else — missing, a bool, "50 lb", NaN, inf, too many decimals — is a
    ValueError rather than a silent coercion to 0 or a silently rounded value."""
    value = raw.get("weight")
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"set {number}: weight must be a number")
    if value is None:
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"set {number}: weight must be a number") from None
    if not math.isfinite(value):
        raise ValueError(f"set {number}: weight must be a number")
    if matching:
        if value < 0:
            raise ValueError(f"set {number}: weight must be non-negative")
        return value  # only for equality against existing data; never build a new action from this
    if unit == "kg":
        return _kg_load(value, number)
    if value < 0 or value > MAX_WEIGHT:
        raise ValueError(f"set {number}: weight must be 0-{MAX_WEIGHT:g}")
    if abs(value * 10 - round(value * 10)) > 1e-9:
        raise ValueError(f"set {number}: weights have at most one decimal place")
    return value


def _whole(raw: JsonObject, key: str, number: int) -> int:
    """A whole-number field (reps, seconds, level): an int, an integral float or a numeric string.
    Bools and fractional values (8.9 reps) are a ValueError, never truncated. Missing -> 0."""
    value = raw.get(key)
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"set {number}: {key} must be a whole number")
    try:
        as_float = float(value)
    except (ValueError, OverflowError):
        raise ValueError(f"set {number}: {key} must be a whole number") from None
    if not math.isfinite(as_float) or as_float != int(as_float):
        raise ValueError(f"set {number}: {key} must be a whole number")
    return int(as_float)


def _set_side(raw: JsonObject, number: int) -> int | None:
    """None/0 (no side), or 1 (left) / 2 (right) as an int."""
    value = raw.get("side")
    error = ValueError(f"set {number}: side must be 1 (left) or 2 (right)")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise error
    try:
        as_float = float(value)
    except (ValueError, OverflowError):
        raise error from None
    if as_float not in (0, 1, 2):
        raise error
    return int(as_float) or None


def _set_mode(raw: JsonObject, number: int, *, matching: bool) -> int:
    """Parse known modes for writes; a stored unknown code can only be matched, not invented."""
    value = raw.get("mode")
    if value is None:
        return 1
    if isinstance(value, str) and value.strip().lower() in SET_MODES:
        return SET_MODES[value.strip().lower()]
    if type(value) is int and (value in MODE_NAMES or matching and value > 0):
        return value
    raise ValueError(f"set {number}: mode must be one of {', '.join(SET_MODES)}")


def mode_name(code: int | str | None) -> str | int:
    """A sportMode code as its name; an unknown code stays a number."""
    code = _int(code, 1) or 1
    return MODE_NAMES.get(code, code)


def _kg_load(weight: float, number: int) -> float:
    """A kg template load is a 0.5 kg step below HALF_KG_BELOW and whole kg from it, up to MAX_KG.
    Refused up front with the nearest loads, rather than letting Speediance cut it and the read-back
    fail."""
    if weight > MAX_KG + FLOAT_DRIFT:
        raise ValueError(f"set {number}: the machine's maximum is {MAX_KG} kg")
    if weight < -FLOAT_DRIFT:
        raise ValueError(f"set {number}: weight must be non-negative")
    step = 0.5 if weight < HALF_KG_BELOW else 1
    nearest = round(weight / step) * step
    if abs(weight - nearest) <= FLOAT_DRIFT:
        return float(nearest)
    if weight < HALF_KG_BELOW:
        low = int(weight * 2) / 2
        raise ValueError(f"set {number}: {weight:g} kg can't be saved in a template — below "
                         f"{HALF_KG_BELOW} kg loads go in 0.5 kg steps, so use {low:g} or {low + 0.5:g}")
    low, high = int(weight), int(weight) + 1
    raise ValueError(f"set {number}: {weight:g} kg can't be saved in a template — from {HALF_KG_BELOW} kg "
                     f"templates hold whole kg only, so use {low} or {high}")


def rm_preset_for(sets: Sequence[RepTargets], requested: object = None) -> int | None:
    """Select a preset compatible with every reps/RM pair, or validate an explicit name or ID."""
    has_rm = [s.get("rm") is not None for s in sets]
    explicit = requested not in (None, "")
    if not any(has_rm):
        if explicit:
            raise ValueError("rm_preset requires an rm on every set")
        return None
    if not all(has_rm):
        raise ValueError("a movement must use RM on every set or direct weight on every set")
    options = RM_PRESETS
    if explicit:
        key = str(requested).strip().lower().replace(" ", "_")
        options = {name: p for name, p in RM_PRESETS.items() if key in (name, str(p[0]))}
        if not options:
            raise ValueError(f"rm_preset must be one of {', '.join(RM_PRESETS)} (or IDs 1, 5, 3)")
    for pid, (rep_min, rep_max), (rm_min, rm_max) in options.values():
        if all(rep_min <= s["reps"] <= rep_max and rm_min <= s["rm"] <= rm_max and s["rm"] >= s["reps"]
               for s in sets):
            return pid
    profiles = "; ".join(f"{name}: reps {r[0]}-{r[1]}, RM {m[0]}-{m[1]}" for name, (_, r, m) in options.items())
    raise ValueError(f"these reps/RM pairs fit no requested Speediance RM preset ({profiles})")


def validate_sets(kind: ExerciseKind, sets: object, default_rest: int = 60, *, unit: str | None = None,
                  matching: bool = False) -> list[PrescribedSet]:
    """Validate new sets; matching=True only parses loads for equality with existing wire data."""
    if not isinstance(sets, list) or not sets:
        raise ValueError("needs at least one set")
    if len(sets) > 20:
        raise ValueError("at most 20 sets per exercise")
    out: list[PrescribedSet] = []
    for number, raw in enumerate(sets, 1):
        if not isinstance(raw, dict):
            raise ValueError(f"set {number} must be an object")
        side = _set_side(raw, number)
        mode = _set_mode(raw, number, matching=matching)
        rest_value = raw.get("rest", raw.get("rest_seconds"))
        rest = default_rest if rest_value is None else _whole({"rest": rest_value}, "rest", number)
        if not 0 <= rest <= 600:
            raise ValueError(f"set {number}: rest must be 0-600 seconds")
        if kind == "reps":
            reps = _whole(raw, "reps", number)
            if not 1 <= reps <= 100:
                raise ValueError(f"set {number}: reps must be 1-100")
            entry: PrescribedSet = {"reps": reps, "side": side, "rest": rest, "mode": mode}
            if raw.get("rm") is not None:
                rm = _whole(raw, "rm", number)
                if not 1 <= rm <= 30:
                    raise ValueError(f"set {number}: rm must be 1-30")
                if rm < reps:
                    raise ValueError(f"set {number}: rm must be at least reps")
                weight = RM_PLACEHOLDER_WEIGHT if raw.get("weight") is None else _weight(raw, number, matching=True)
                if weight > MAX_WEIGHT:
                    raise ValueError(f"set {number}: fallback weight must be 0-{MAX_WEIGHT:g}")
                entry["rm"] = rm
                entry["weight"] = weight
            else:
                entry["weight"] = _weight(raw, number, unit=unit, matching=matching)
            out.append(entry)
        else:
            if raw.get("rm") is not None:
                raise ValueError(f"set {number}: rm applies to reps sets only")
            seconds = _whole(raw, "seconds", number)
            if not 1 <= seconds <= 3600:
                raise ValueError(f"set {number}: this movement is timed, so give seconds (1-3600)")
            level = None
            if kind == "level":
                level = _whole(raw, "level", number)
                if level < 1:
                    raise ValueError(f"set {number}: Vita movements need a level of 1 or more")
            out.append({"seconds": seconds, "level": level, "side": side, "rest": rest, "mode": mode})
    return out


def _side(spec: WorkoutMovement, raw: PrescribedSet, index: int) -> str:
    if raw.get("side"):
        return str(raw["side"])
    if spec["unilateral"]:
        return "1" if index % 2 == 0 else "2"
    return "0"


def _stored_mode_csv(spec: WorkoutMovement, key: str, count: int) -> str:
    """A spec's optional stored `selectCompletionMethod` CSV, when its entry count matches the set
    count; otherwise the "1" per set default."""
    values = _csv(spec.get(key))
    if len(values) == count:
        return ",".join(values)
    return ",".join("1" for _ in range(count))


def build_template(
    name: str, specs: list[WorkoutMovement], *, unit: str, device_type: int, template_id: int | str | None = None
) -> JsonObject:
    """The body in the account's display unit, which is what verify compares against. `unit` is
    not applied here: the server's unit handling is wire_body's, at save time."""
    actions, total = [], 0.0
    for spec in specs:
        if "storedAction" in spec:
            action = spec["storedAction"]
            actions.append(action)
            if spec["kind"] == "reps" or action.get("capacity") is not None:
                total += stored_capacity(action)
            continue
        sets, kind = spec["sets"], spec["kind"]
        timed = kind != "reps"
        rm_preset = rm_preset_for(sets, spec.get("rmPreset"))
        if timed and rm_preset is not None:
            raise ValueError("rm applies to reps sets only")
        capacity = 0.0 if timed else sum(s["reps"] * s["weight"] for s in sets)
        total += capacity
        rests = ",".join(str(s["rest"]) for s in sets)
        actions.append({
            "groupId": int(spec["groupId"]),
            "actionLibraryId": int(spec["variantId"]),
            "templatePresetId": rm_preset if rm_preset is not None else CUSTOMIZE_PRESET,
            "setsAndReps": ",".join(str(s["seconds"] if timed else s["reps"]) for s in sets),
            "breakTime": rests,
            "breakTime2": rests,
            "sportMode": (",".join(str(s.get("mode", 1)) for s in sets)
                          if any("mode" in s for s in sets) else _stored_mode_csv(spec, "sportMode", len(sets))),
            "leftRight": ",".join(_side(spec, s, i) for i, s in enumerate(sets)),
            "selectCompletionMethod": _stored_mode_csv(spec, "selectCompletionMethod", len(sets)),
            "completionMethod": ",".join(("2" if timed else "1") for _ in sets),
            "countType": ",".join(("2" if timed else "1") for _ in sets),
            "weights": (",".join(str(s["weight"]) for s in sets) if rm_preset is not None
                        else ",".join("0" if timed else f"{s['weight']:.1f}" for s in sets)),
            "counterweight2": ",".join(str(s["rm"]) for s in sets) if rm_preset is not None else "",
            "counterweight": "",
            "level": ",".join((str(s["level"]) if kind == "level" else "0") for s in sets),
            "capacity": round(capacity, 1),
        })
    body = {"name": name, "actionLibraryList": actions,
            "totalCapacity": total if any("storedAction" in spec for spec in specs) else round(total, 1),
            "deviceType": int(device_type), "bgColor": 0}
    if template_id is not None:
        body["id"] = int(template_id)
    return body


def wire_body(body: JsonObject, unit: str) -> JsonObject:
    """The body as it goes over the wire. build_template's body is in the account's display unit,
    which is what verify compares the read-back against. On a kg account the server reads a
    non-positive preset's `weights` and `capacity` as pounds and stores them divided by 2.2, and
    reads `totalCapacity` that way whatever the preset, so those go out x2.2. lb accounts go out
    as built. Returns a copy."""
    if unit != "kg":
        return body
    actions = []
    for action in body["actionLibraryList"]:
        action = dict(action)
        if _int(action.get("templatePresetId")) <= 0:
            if action.get("weights") not in (None, ""):
                # Use decimal arithmetic: an existing load can have more precision than a newly
                # programmed load, and copying it must not quantize it onto the new-load grid.
                action["weights"] = ",".join(_scale_weight(w) for w in _csv(action["weights"]))
            if action.get("capacity") is not None:
                action["capacity"] = float(Decimal(str(action["capacity"])) * Decimal(str(KG_LB_SCALE)))
        actions.append(action)
    return {**body, "actionLibraryList": actions,
            "totalCapacity": float(Decimal(str(body["totalCapacity"])) * Decimal(str(KG_LB_SCALE)))}


def _scale_weight(value: str) -> str:
    scaled = Decimal(value) * Decimal(str(KG_LB_SCALE))
    if not scaled:
        return "0"
    if scaled.adjusted() < -6:
        return str(scaled.normalize())  # avoid expanding a very small exponent into a long CSV token
    text = format(scaled, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def stored_actions(detail: JsonObject) -> list[JsonObject]:
    """Template detail order; refuse a partial/malformed prescription before a full-list edit."""
    actions = detail.get("actionLibraryList")
    if not isinstance(actions, list) or not actions or not all(isinstance(a, dict) for a in actions):
        raise ValueError("Speediance returned no usable actionLibraryList")
    return sorted(actions, key=lambda a: _whole(a, "sort", 0))


def stored_number(value: float | str | None) -> float | None:
    n = _float(value) if not isinstance(value, bool) else None
    return n if n is not None and math.isfinite(n) and n >= 0 else None


def stored_capacity(action: JsonObject) -> float:
    """Use stored capacity if available; a legacy detail can omit the derived value."""
    if action.get("capacity") is not None:
        capacity = stored_number(action["capacity"])
        if capacity is None:
            raise ValueError("stored capacity is not a finite non-negative number")
        return capacity
    return sum(int(c) * float(w) for c, w in zip(_csv(action.get("setsAndReps")), _csv(action.get("weights"))))


_COMPLETION_FIELDS = ("completionMethod", "countType")


def _valid_set_field(key: str, value: object, count: int) -> bool:
    # Detail can return completion fields as movement-wide library integers, not set lists.
    if key in _COMPLETION_FIELDS and type(value) is int:
        return value >= 0
    parts = _csv(value)
    return not parts or (len(parts) == count and all(v.isascii() and v.isdigit() for v in parts))


def preserve_action(action: JsonObject, *, group_id: int, kind: str, unit: str) -> JsonObject:
    """Copy the writable prescription, never read-side metadata or synthesized set defaults."""
    counts = _csv(action.get("setsAndReps"))
    if not counts or not all(c.isascii() and c.isdigit() and int(c) > 0 for c in counts):
        raise ValueError("stored reps/seconds are missing or invalid")
    preset = action.get("templatePresetId")
    if preset not in (None, "") and _whole(action, "templatePresetId", 0) not in (0, *PRESET_NAMES):
        raise ValueError(f"stored preset {preset!r} cannot be preserved safely")
    for key in ("breakTime", "breakTime2", "sportMode", "leftRight", "selectCompletionMethod", "completionMethod",
                "countType", "level"):
        if not _valid_set_field(key, action.get(key), len(counts)):
            raise ValueError(f"stored {key} is invalid or does not match the set count")
    if any(x not in ("0", "1", "2") for x in _csv(action.get("leftRight"))):
        raise ValueError("stored side is invalid")
    if kind == "level" and (not _csv(action.get("level")) or any(int(v) < 1 for v in _csv(action["level"]))):
        raise ValueError("stored Vita level is missing or invalid")
    weights = _csv(action.get("weights"))
    if (kind == "reps" or weights) and (len(weights) != len(counts) or any(stored_number(v) is None for v in weights)):
        raise ValueError("stored weights are missing or invalid")
    if kind == "reps" and unit == "kg" and _int(preset) <= 0:
        for number, weight in enumerate(weights, 1):
            _kg_load(float(weight), number)  # a re-save would otherwise knowingly truncate it
    for key in ("counterweight", "counterweight2"):
        counter = action.get(key)
        if counter is not None and (isinstance(counter, bool) or not isinstance(counter, (str, int, float))):
            raise ValueError(f"stored {key} cannot be preserved safely")
    if _int(preset) in RM_PRESET_IDS and any(not part for part in _csv(action.get("counterweight2"))):
        raise ValueError("stored RM/counterweight2 is incomplete")
    stored_capacity(action)
    output = {key: action[key] for key in ACTION_WRITE_FIELDS if key in action}
    rest, rest2 = _csv(action.get("breakTime")), _csv(action.get("breakTime2"))
    if not (rest or rest2):
        raise ValueError("stored rest is missing")
    if not rest:
        output["breakTime"] = ",".join(rest2)
    if not rest2:
        output["breakTime2"] = ",".join(rest)
    if output.get("groupId") in (None, "", 0, "0"):
        output["groupId"] = group_id
    return output


def _has_timed_set(count_type: object) -> bool:
    # A scalar library countType can be 2 for reps; string values describe individual sets.
    return isinstance(count_type, str) and any(v.lstrip("0") == "2" for v in _csv(count_type))


def change_weights(
    spec: WorkoutMovement, weights: list[float | None], *, unit: str, switch_to_customize: bool,
) -> bool:
    """Edit a preserved action in display units. Return whether the prescription changed."""
    action = spec["storedAction"]
    if (spec["kind"] != "reps" or _has_timed_set(action.get("countType"))
            or any(v != "1" for v in _csv(action.get("completionMethod")))
            or any(v != "0" for v in _csv(action.get("level")))):
        raise ValueError("only repetition exercises take direct weights")
    loads = _csv(action["weights"])
    if len(weights) != len(loads) or all(w is None for w in weights):
        raise ValueError("provide one weight or null per set, including at least one weight")
    preset = str(action.get("templatePresetId"))
    if preset in {str(pid) for pid in RM_PRESET_IDS}:
        if action.get("counterweight2") or action.get("counterweight"):
            raise ValueError("cannot replace an RM or counterweight prescription")
        if not switch_to_customize or None in weights:
            raise ValueError("this preset may override weights. Switching to direct loads requires explicit "
                             "switch_to_customize=true and a weight for every set")
    elif preset != str(CUSTOMIZE_PRESET) or switch_to_customize:
        raise ValueError("expected Customize (-1) for a direct edit or a supported preset for conversion")

    changed = switch_to_customize
    for i, value in enumerate(weights):
        if value is not None:
            load = _weight({"weight": value}, i + 1, unit=unit)
            if not _same_load(float(loads[i]), load):
                loads[i] = f"{load:.1f}"
                changed = True
    if changed:
        if switch_to_customize:
            action["templatePresetId"] = CUSTOMIZE_PRESET
        action["weights"] = ",".join(loads)
        counts = _csv(action["setsAndReps"])
        action["capacity"] = float(sum(int(c) * Decimal(w) for c, w in zip(counts, loads, strict=True)))
    return changed


def matches_prescription(action: JsonObject, spec: WorkoutMovement, original: JsonObject) -> bool:
    """Compare only user-visible prescription, before carrying any opaque metadata."""
    requested = spec["sets"]
    stored = read_template({"actionLibraryList": [action]})["exercises"][0]["sets"]
    if len(stored) != len(requested):
        return False
    stored_preset = _int(action.get("templatePresetId"))
    if stored_preset > 0 and spec.get("rmPreset") is None:
        # A plain weight prescription is Customize. Only a pinned get_workout roundtrip
        # explicitly retaining the same preset may carry opaque positive-preset metadata.
        variant = original.get("actionLibraryId", original.get("action_library_id"))
        if str(variant) != str(action.get("actionLibraryId")) or str(original.get("presetId")) != str(stored_preset):
            return False
    if spec.get("rmPreset") is not None and original.get("rm_preset") not in (None, ""):
        if _int(action.get("templatePresetId")) != spec["rmPreset"]:
            return False
    for index, (s, r, raw) in enumerate(zip(stored, requested, original["sets"])):
        if s["count"] != r.get("reps", r.get("seconds")) or (s["rest"] if s["rest"] is not None else 60) != r["rest"]:
            return False
        if "mode" in raw and raw["mode"] is not None and s["mode"] != r["mode"]:
            return False
        side = r["side"] if "side" in raw else int(_side(spec, r, index)) or None
        if s["side"] != side or (spec["kind"] == "level" and s["level"] != r["level"]):
            return False
        if spec["kind"] == "reps":
            if s.get("rm") != r.get("rm"):
                return False
            # get_workout's legacy response projects missing weights to zero. A match here must
            # pass preserve_action's raw validation before it can be re-posted.
            if r.get("rm") is None and not _same_load(s["weight"] or 0.0, r["weight"]):
                return False
    completion = spec.get("selectCompletionMethod")
    return completion is None or _csv(completion) == (_csv(action.get("selectCompletionMethod")) or ["1"] * len(stored))


def _same_load(a: float | None, b: float | None) -> bool:
    return a is not None and b is not None and math.isclose(a, b, rel_tol=0, abs_tol=FLOAT_DRIFT)


def _stored_rm(action: JsonObject) -> tuple[int, list[int]] | None:
    """Only a complete, supported reps profile identifies an RM movement; other counters are opaque."""
    pid = str(action.get("templatePresetId"))
    if pid not in {str(p) for p in RM_PRESET_IDS}:
        return None
    for key in ("countType", "completionMethod"):
        if any(value != "1" for value in _csv(action.get(key))):
            return None
    if any(value != "0" for value in _csv(action.get("level"))):
        return None
    counts, rms = _csv(action.get("setsAndReps")), _csv(action.get("counterweight2"))
    if len(counts) != len(rms) or not counts or not all(n.isascii() and n.isdigit() for n in counts + rms):
        return None
    pairs: list[RepTargets] = [{"reps": int(count), "rm": int(rm)} for count, rm in zip(counts, rms)]
    try:
        rm_preset_for(pairs, pid)
    except ValueError:
        return None
    return int(pid), [pair["rm"] for pair in pairs]


def read_template(detail: JsonObject) -> JsonObject:
    actions = sorted((detail or {}).get("actionLibraryList") or [], key=lambda a: a.get("sort") or 0)
    exercises = []
    for action in actions:
        counts, weights = _csv(action.get("setsAndReps")), _csv(action.get("weights"))
        levels, sides = _csv(action.get("level")), _csv(action.get("leftRight"))
        modes = _csv(action.get("sportMode"))
        rests = _csv(action.get("breakTime2") or action.get("breakTime"))
        rm_profile = _stored_rm(action)
        sets = []
        for i, count in enumerate(counts):
            side = _int(sides[i]) if i < len(sides) else 0
            sets.append({"count": _int(count),
                         "weight": _float(weights[i]) if i < len(weights) else None,
                         "level": _int(levels[i]) if i < len(levels) else 0,
                         "side": side if side in (1, 2) else None,
                         "rest": _optional_int(rests[i]) if i < len(rests) else None,
                         "mode": _int(modes[i], 1) or 1 if i < len(modes) else 1})
            if rm_profile is not None:
                sets[-1]["rm"] = rm_profile[1][i]
        exercises.append({"name": action.get("title") or "", "actionLibraryId": action.get("actionLibraryId"),
                          "presetId": action.get("templatePresetId"),
                          "presetName": PRESET_NAMES.get(_int(action.get("templatePresetId"))),
                          "sets": sets, "sportMode": action.get("sportMode"),
                          "selectCompletionMethod": action.get("selectCompletionMethod")})
        if rm_profile is not None:
            exercises[-1]["rm_preset"] = rm_profile[0]
    return {"id": detail.get("id"), "code": detail.get("code"), "name": detail.get("name"),
            "durationMinute": detail.get("durationMinute"), "exercises": exercises}


def sets_for_kind(kind: str, stored_sets: list[JsonObject], default_rest: int = 60) -> list[JsonObject]:
    out = []
    for s in stored_sets:
        rest = s["rest"] if s["rest"] is not None else default_rest
        if kind == "reps":
            out.append({"reps": s["count"], "weight": s["weight"] or 0.0, "side": s["side"], "rest": rest,
                        "mode": s["mode"]})
            if "rm" in s:
                out[-1]["rm"] = s["rm"]
        else:
            out.append({"seconds": s["count"], "level": (s["level"] or None) if kind == "level" else None,
                        "side": s["side"], "rest": rest, "mode": s["mode"]})
    return out


def verify(
    body: JsonObject, stored: JsonObject | None, *, preserve: bool = False,
    preserved_exercises: frozenset[int] = frozenset(),
) -> list[str]:
    """Compare sent and stored prescriptions; check completion form at the given 1-based positions."""
    sent = body["actionLibraryList"]
    got = sorted((stored or {}).get("actionLibraryList") or [], key=lambda a: a.get("sort") or 0)
    if len(sent) != len(got):
        return [f"sent {len(sent)} exercises, Speediance stored {len(got)}"]
    problems = []
    if preserve and stored is not None:
        if stored.get("name", body["name"]) != body["name"]:
            problems.append("template name changed")
        if str(stored.get("bgColor", 0)) != str(body["bgColor"]):
            problems.append("template background color changed")
        if any(type(a.get("sort")) is not int for a in got) or len({a["sort"] for a in got}) != len(got):
            problems.append("ambiguous stored exercise order")
    for number, (s, g) in enumerate(zip(sent, got), 1):
        label = g.get("title") or f"exercise {number}"
        rm_profile = _stored_rm(s)
        if str(s["actionLibraryId"]) != str(g.get("actionLibraryId")):
            problems.append(f"{label}: exercise sent {s['actionLibraryId']} but stored {g.get('actionLibraryId')}")
        fields = (("setsAndReps", "reps/seconds", None), ("leftRight", "sides", "0"),
                  ("level", "levels", "0"), ("sportMode", "set modes", "1"),
                  ("selectCompletionMethod", "selectCompletionMethod", "1"),
                  ("completionMethod", "completionMethod", "1"), ("countType", "countType", "1"),
                  ("breakTime2", "rest", None), ("breakTime", "breakTime", None),
                  ("counterweight", "counterweight", None),
                  ("counterweight2", "RM" if rm_profile is not None else "counterweight2", None))
        count = len(_csv(s["setsAndReps"]))
        stored_count = len(_csv(g.get("setsAndReps")))
        preserved_exercise = number in preserved_exercises
        for key, desc, default in fields:
            strict_completion = key in _COMPLETION_FIELDS and (preserve or preserved_exercise)
            if strict_completion and not _valid_set_field(key, g.get(key), stored_count):
                problems.append(f"{label}: stored {key} {g.get(key)!r} is invalid for {stored_count} sets")
                continue
            sent_parts, got_parts = _csv(s.get(key)), _csv(g.get(key))
            if (strict_completion and key == "countType" and sent_parts
                    and _has_timed_set(s.get(key)) != _has_timed_set(g.get(key))):
                problems.append(f"{label}: countType changed timed-set meaning "
                                f"(sent {s.get(key)!r}, stored {g.get(key)!r})")
                continue
            if (preserved_exercise and strict_completion and sent_parts and got_parts
                    and type(s.get(key)) is not type(g.get(key))):
                problems.append(f"{label}: {key} changed field form (sent {s.get(key)!r}, stored {g.get(key)!r})")
                continue
            other_rest = {"breakTime": "breakTime2", "breakTime2": "breakTime"}.get(key)
            if other_rest and not got_parts and sent_parts == _csv(s.get(other_rest)):
                got_parts = _csv(g.get(other_rest))  # older detail omits the duplicate rest field
            if key in _COMPLETION_FIELDS and _csv(s.get("level")) not in ([], ["0"] * count):
                default = "2"  # legacy Vita details omit these when using the ordinary timed mode
            if default is not None and not ((preserve or strict_completion) and sent_parts):
                sent_parts = sent_parts or [default] * count
                got_parts = got_parts or [default] * count
            if sent_parts != got_parts:
                problems.append(f"{label}: {desc} sent {s.get(key)} but stored {g.get(key)}")
        sent_w = [_float(x) for x in _csv(s.get("weights"))]
        got_w = [_float(x) for x in _csv(g.get("weights"))]
        timed = _csv(s.get("countType")) == ["2"] * count or _csv(s.get("completionMethod")) == ["2"] * count
        if preserve or (rm_profile is None and (got_w or sent_w and (not timed or any(sent_w)))):
            if len(sent_w) != len(got_w) or any(not _same_load(a, b) for a, b in zip(sent_w, got_w)):
                problems.append(f"{label}: weights sent {s.get('weights')} but stored {g.get('weights')}")
        if str(s.get("templatePresetId")) != str(g.get("templatePresetId")):
            problems.append(f"{label}: preset sent {s.get('templatePresetId')} but stored {g.get('templatePresetId')}")
        if g.get("groupId") is not None and str(s.get("groupId")) != str(g["groupId"]):
            problems.append(f"{label}: group sent {s.get('groupId')} but stored {g['groupId']}")
    return problems


def rounded_loads(body: JsonObject, stored: JsonObject | None, *, unit: str) -> list[str]:
    """Explain apparent whole-kg truncations, without treating them as successful verification."""
    if unit != "kg":
        return []
    sent = body["actionLibraryList"]
    got = sorted((stored or {}).get("actionLibraryList") or [], key=lambda a: a.get("sort") or 0)
    if len(sent) != len(got):
        return []
    notes = []
    for number, (s, g) in enumerate(zip(sent, got), 1):
        if _int(s.get("templatePresetId")) > 0 or str(s["actionLibraryId"]) != str(g.get("actionLibraryId")):
            continue
        asked, saved = _csv(s.get("weights")), _csv(g.get("weights"))
        if len(asked) != len(saved):
            continue
        for index, (a, b) in enumerate(zip(asked, saved), 1):
            expected, actual = _float(a), _float(b)
            if expected is not None and actual is not None and expected - actual > FLOAT_DRIFT:
                if _same_load(actual, math.floor(expected)):
                    label = g.get("title") or f"exercise {number}"
                    notes.append(f"{label}, set {index}: asked {expected:g} kg, saved {actual:g} kg")
    return notes
