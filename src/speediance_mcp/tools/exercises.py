from __future__ import annotations

from mcp.server.mcpserver.exceptions import ToolError

from ..library import accessory_names, equipment_key, filter_exercises, summarize_exercise
from ..memory import Preferences
from ..models import JsonObject
from ..speediance.client import DEFAULT_LANGUAGE, AuthExpired, NotFound, SpeedianceError
from ._common import AmbiguousExercise, library_items, require_group_id, resolve_group
from .context import App

MAX_HISTORY = 500
LIST_FIELDS = ("groupId", "name", "category", "bodyParts", "muscles", "equipment", "unilateral", "kind", "mark")


def _equipment_preferences(app: App, language: str, preferences: Preferences) -> tuple[set[int], set[int]]:
    """Resolve localized and legacy English equipment names to the catalog's stable IDs."""
    try:
        local = accessory_names(app.api.accessories(language=language))
        english = (local if language == DEFAULT_LANGUAGE
                   else accessory_names(app.api.accessories(language=DEFAULT_LANGUAGE)))
    except AuthExpired:
        raise
    except SpeedianceError as exc:
        raise ToolError("Could not check saved equipment against the localized catalog. Retry, or run "
                        "`speediance-mcp login --language en` and review the saved preferences.") from exc

    english_ids: dict[str, set[int]] = {}
    for gear_id, name in english.items():
        if gear_id > 0 and name:
            english_ids.setdefault(equipment_key(name), set()).add(gear_id)
    aliases = {key: ids.copy() for key, ids in english_ids.items()}
    for gear_id, name in local.items():
        if gear_id > 0 and name:
            aliases.setdefault(equipment_key(name), set()).update(
                english_ids.get(equipment_key(english.get(gear_id, "")), {gear_id}))
    unusable_names = preferences["unusable_equipment"]
    missing = [name for name in unusable_names if equipment_key(name) not in aliases]
    if missing:
        raise ToolError(f"Cannot safely resolve unusable equipment: {', '.join(missing)}. "
                        "Run `speediance-mcp login --language en` and review the saved equipment names, "
                        "or correct `unusable_equipment` with set_preferences after confirming the gear.")
    return ({gear_id for name in preferences["owned_equipment"] for gear_id in aliases.get(equipment_key(name), ())},
            {gear_id for name in unusable_names for gear_id in aliases[equipment_key(name)]})


def list_exercises(
    app: App,
    query: str = "",
    muscle: str = "",
    category: str = "",
    equipment: str = "",
    kind: str = "",
    owned_only: bool = False,
    include_avoided: bool = False,
    limit: int = 60,
) -> JsonObject:
    """Search the Speediance exercise library. Filters: name words (`query`), body part or muscle
    (`muscle`, e.g. "chest", "biceps"), library tab (`category`), equipment name, `kind`
    ("reps", "timed" or "level" for Vita), and
    `owned_only` (only moves whose equipment you own — set it with set_preferences(owned_equipment)).
    Movements needing equipment listed in set_preferences(unusable_equipment) are ALWAYS hidden.
    ⊘avoided movements are hidden unless include_avoided=true; ★preferred ones sort first.
    The first call downloads the library (~30 s); later calls use a 24-hour cache."""
    marks = app.memory.marks()
    preferences = app.memory.preferences()
    owned = preferences["owned_equipment"]
    unusable = preferences["unusable_equipment"]
    language = app.api.client.language
    match_ids = bool(unusable or (language != DEFAULT_LANGUAGE and owned_only and owned))
    if match_ids:
        owned_ids, unusable_ids = _equipment_preferences(app, language, preferences)
    else:
        owned_ids, unusable_ids = set(), set()
    if owned_only and not owned:
        raise ToolError("No owned equipment is saved yet. Call list_accessories, then "
                        "set_preferences(owned_equipment=[names]).")
    items = library_items(app, language=language)
    if match_ids:
        items = [i for i in items if not unusable_ids.intersection(i["equipmentIds"])]
    if language != DEFAULT_LANGUAGE:
        if owned_only:
            items = [i for i in items if owned_ids.issuperset(i["equipmentIds"])]
        owned_only = False  # already matched on IDs instead of translated names
    rows = filter_exercises(items, query=query, muscle=muscle, category=category, equipment=equipment,
                            kind=kind, owned=owned, owned_only=owned_only, marks=marks, include_avoided=include_avoided,
                            limit=max(1, min(int(limit), 200)), unusable=unusable)
    return {"count": len(rows), "displayUnit": app.api.unit,
            "exercises": [{k: row.get(k) for k in LIST_FIELDS} for row in rows]}


def get_exercise(app: App, group_id: int) -> JsonObject:
    """One movement's details: muscles, equipment, whether it's unilateral (one side at a time —
    matters when building workouts), form description and cues, image and video."""
    try:
        raw = app.api.exercise(group_id)
    except NotFound:
        raw = None
    if not raw:
        raise ToolError(f"No exercise with group_id {group_id}.")
    item = dict(summarize_exercise(raw, accessory_names(app.api.accessories())))
    variants = raw.get("actionLibraryList") or []
    item.pop("equipmentIds")
    return {**item,
            "description": raw.get("context") or raw.get("showDetails") or "",
            "cues": {k: raw[k] for k in ("motionFeeling", "breathingRate", "errorCorrection") if raw.get(k)},
            "image": raw.get("img"),
            "video": variants[0].get("videoPath") if variants else None,
            "mark": (app.memory.marks().get(int(group_id)) or {}).get("mark")}


def mark_exercise(app: App, mark: str, group_id: int = 0, name: str = "", reason: str = "") -> JsonObject:
    """Mark a movement ★preferred, ⊘avoided, or clear it ("none"). Identify it by group_id, or by
    `name` when you have no id (an ambiguous name marks nothing and lists candidates). Use when the
    user makes a LASTING per-exercise preference clear (it always hurts / they love it). Avoided moves
    are never programmed unless the user asks for them by name.
    reason: optional short note on why (e.g. 'left shoulder'), shown to you and in the web app."""
    if str(mark).strip().lower() not in ("preferred", "avoided", "none"):
        raise ToolError("mark must be 'preferred', 'avoided' or 'none'.")
    item = resolve_group(app, name, group_id)
    try:
        return app.memory.mark_exercise(require_group_id(item), mark, item["name"], reason)
    except ValueError as exc:
        raise ToolError(str(exc)) from None


def list_accessories(app: App) -> JsonObject:
    """Speediance's accessory catalog (bars, handles, rope, benches, AeroRow...), deduplicated by name,
    each flagged `owned` and `usable`. Save what the user owns with set_preferences(owned_equipment=[names])."""
    preferences = app.memory.preferences()
    owned = {equipment_key(o) for o in preferences["owned_equipment"]}
    unusable = {equipment_key(u) for u in preferences["unusable_equipment"]}
    language = app.api.client.language
    match_ids = bool(unusable or (language != DEFAULT_LANGUAGE and owned))
    if match_ids:
        owned_ids, unusable_ids = _equipment_preferences(app, language, preferences)
    by_name: dict[str, JsonObject] = {}
    for item in app.api.accessories(language=language):
        name = str(item.get("name", "")).strip()
        if not name:
            continue
        entry = by_name.setdefault(name.lower(), {"name": name, "ids": [],
                                                  "type": "furniture" if item.get("type") == 1 else "attachment"})
        entry["ids"].append(item.get("id"))
    rows = []
    for name, entry in sorted(by_name.items()):
        ids = accessory_names([{"id": gear_id, "name": name} for gear_id in entry["ids"]]) if match_ids else {}
        key = equipment_key(name)
        rows.append({**entry, "owned": key in owned or (match_ids and bool(owned_ids.intersection(ids))),
                     "usable": key not in unusable and not (match_ids and unusable_ids.intersection(ids))})
    return {"accessories": rows,
            "hint": "Save owned items with set_preferences(owned_equipment=[names]); "
                    "list_exercises(owned_only=true) then hides moves needing anything else. "
                    "Gear owned but unusable goes in set_preferences(unusable_equipment=[names]) — "
                    "those movements are hidden everywhere and must never be planned."}


def get_exercise_history(app: App, exercise: str = "", groupId: int = 0, limit: int = 50) -> JsonObject:
    """The long-run trend for ONE movement, oldest -> newest: the "how is my bench press going?" tool.
    Give the name as the user says it, or a groupId. If several exercises match, nothing is fetched and
    the reply is {needsPick:true, matches:[...]} — ask which one.

    IMPORTANT — these are WEEKS, not sessions. Speediance only serves this movement's history bucketed
    by week: each entry covers a Sunday-to-Saturday week (`weekStarting`), so `volume` is that WHOLE
    week's volume and may combine several sessions. `topWeight` is a real heaviest set and is safe to
    compare. Never describe an entry as a session or a day, never say a movement was done ON
    weekStarting, and never read `volume` as one workout's volume. For what was done in a single
    session, use get_session_detail; for how a movement is trending over months, use this."""
    try:
        item = resolve_group(app, exercise, groupId)
    except AmbiguousExercise as exc:
        return {"needsPick": True, "matches": exc.matches}
    rows = sorted(app.api.exercise_stats(require_group_id(item), max_weeks=max(1, min(int(limit), MAX_HISTORY))),
                  key=lambda r: str(r.get("dayStr", "")))
    weeks = []
    for row in rows:
        entry = {"weekStarting": row.get("dayStr"), "topWeight": row.get("maxWeight"),
                 "weekVolume": row.get("totalCapacity")}
        if row.get("minWeight") not in (None, row.get("maxWeight")):
            entry["minWeight"] = row.get("minWeight")
        weeks.append(entry)
    head = {"exercise": {"groupId": item["groupId"], "name": item["name"],
                         "muscle": next(iter(item["muscles"]), None), "equipment": item["equipment"],
                         "kind": item["kind"]},
            "displayUnit": app.api.unit, "source": "userActionStatPage", "granularity": "week"}
    if not weeks:
        return {**head, "weeks": [], "summary": {"weeks": 0}, "note": "No logged history for this movement yet."}
    best = max(weeks, key=lambda w: w["topWeight"] or 0)
    best_volume = max(weeks, key=lambda w: w["weekVolume"] or 0)
    return {**head, "weeks": weeks,
            "summary": {"weeks": len(weeks), "firstSeen": weeks[0]["weekStarting"],
                        "lastSeen": weeks[-1]["weekStarting"],
                        "latestTopWeight": weeks[-1]["topWeight"],
                        "bestWeight": {"value": best["topWeight"], "weekStarting": best["weekStarting"]},
                        "bestWeekVolume": {"value": best_volume["weekVolume"],
                                           "weekStarting": best_volume["weekStarting"]}},
            "note": ("One entry per WEEK (Sunday-to-Saturday, labelled with that week's Monday), not per "
                     "session — Speediance serves no finer granularity for a movement. weekVolume may "
                     "combine several sessions; topWeight is a genuine heaviest set.")}
