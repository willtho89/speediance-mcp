"""The exercise catalog: summarize raw library items, filter them, resolve names. Pure."""

from __future__ import annotations

from math import isfinite

from .models import JsonObject, LibraryExercise
from .speediance.parsing import kind_of


def accessory_names(catalog: list[JsonObject]) -> dict[int, str]:
    """accessory id -> name. Exercises reference the small ids (1 Flat Bench, 4 Barbell, 5 Handles...)."""
    out = {}
    for item in catalog or []:
        try:
            out[int(item["id"])] = str(item.get("name", "")).strip()
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _ids(csv: object) -> list[int]:
    return [int(x) for x in str(csv or "").split(",") if x.strip().isdigit()]


def exercise_group_id(value: object) -> int | None:
    """Normalize a positive library ID without rounding or treating bool as int."""
    if isinstance(value, str):
        value = value.strip()
        if not value.isascii() or not value.isdecimal():
            return None
        try:
            value = int(value)
        except ValueError:
            return None
    return value if type(value) is int and value > 0 else None


def _recommended_weight_kg(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        weight = float(value)
    except (ValueError, OverflowError):
        return None
    return weight if isfinite(weight) and weight >= 0 else None


def summarize_exercise(raw: JsonObject, names: dict[int, str] | None = None) -> LibraryExercise:
    names = names or {}
    main = raw.get("mainMuscleGroupList") or []
    aux = raw.get("auxiliaryMuscleGroupList") or []
    equipment_ids = _ids(raw.get("accessories"))
    return {
        "groupId": exercise_group_id(raw.get("id")),
        "name": raw.get("title") or "",
        "category": raw.get("tabName") or "",
        "bodyParts": sorted({m.get("categoryName") for m in main if m.get("categoryName")}),
        "muscles": [m.get("muscleGroupName") for m in main if m.get("muscleGroupName")],
        "secondaryMuscles": [m.get("muscleGroupName") for m in aux if m.get("muscleGroupName")],
        "equipmentIds": equipment_ids,
        "equipment": [names.get(i, f"accessory {i}") for i in equipment_ids],
        "unilateral": raw.get("isLeftRight") == 1,
        "kind": kind_of(raw),
        "recommendedWeightKg": _recommended_weight_kg(raw.get("recommendedWeight")),
    }


def variant_id(raw: JsonObject) -> int | None:
    variants = raw.get("actionLibraryList") or []
    return variants[0].get("id") if variants else None


def _norm(text: object) -> str:
    return " ".join(str(text or "").lower().split())


def equipment_key(name: str) -> str:
    """The accessory service calls the same bar 'Barbell' (legacy) and 'Barbell Bar' (new)."""
    key = _norm(name)
    return "barbell" if key == "barbell bar" else key


def resolve_exercise(items: list[LibraryExercise], name: str) -> tuple[LibraryExercise | None, list[LibraryExercise]]:
    """Exact name, then a unique prefix, then a unique all-words match. Ambiguity returns candidates."""
    query = _norm(name)
    if not query:
        return None, []
    exact = [i for i in items if _norm(i["name"]) == query]
    if exact:
        return exact[0], []
    words = query.split()
    for group in ([i for i in items if _norm(i["name"]).startswith(query)],
                  [i for i in items if all(w in _norm(i["name"]) for w in words)]):
        if len(group) == 1:
            return group[0], []
        if group:
            return None, group[:10]
    return None, []


def filter_exercises(items: list[LibraryExercise], *, query: str = "", muscle: str = "", category: str = "",
                     equipment: str = "", kind: str = "", owned: list[str] | None = None, owned_only: bool = False,
                     marks: dict[int, JsonObject] | None = None, include_avoided: bool = False, limit: int = 60,
                     unusable: list[str] | None = None) -> list[LibraryExercise]:
    marks = marks or {}
    owned_set = {equipment_key(o) for o in (owned or [])}
    # Equipment owned but unusable is worse than unowned: the move looks available.
    unusable_set = {equipment_key(u) for u in (unusable or [])}
    words = _norm(query).split()
    out: list[LibraryExercise] = []
    for item in items:
        group_id = item["groupId"]
        mark = marks.get(group_id, {}).get("mark") if group_id is not None else None
        if mark == "avoided" and not include_avoided:
            continue
        if words and not all(w in _norm(item["name"]) for w in words):
            continue
        if muscle and not any(_norm(muscle) in _norm(x) for x in item["bodyParts"] + item["muscles"]):
            continue
        if kind and _norm(kind) != item["kind"]:
            continue
        if category and _norm(category) not in _norm(item["category"]):
            continue
        if equipment and not any(_norm(equipment) in _norm(e) for e in item["equipment"]):
            continue
        if owned_only and not all(equipment_key(e) in owned_set for e in item["equipment"]):
            continue
        if unusable_set and any(equipment_key(e) in unusable_set for e in item["equipment"]):
            continue
        out.append({**item, "mark": mark})
    out.sort(key=lambda i: (i["mark"] != "preferred", i["name"].lower()))
    return out[:limit]
