from __future__ import annotations

from typing import Annotated

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from ..library import accessory_names, exercise_group_id, summarize_exercise, variant_id
from ..models import JsonObject, LibraryExercise
from ..speediance.api import PLAN_CALENDAR_TYPES, InvalidCoursePlan, InvalidTemplateList, PlanNotFound
from ..speediance.client import Rejected, SpeedianceError
from ..speediance.course import course_actions, group_id, read_course
from ..speediance.writes import (
    WorkoutMovement,
    build_template,
    matches_prescription,
    mode_name,
    preserve_action,
    read_template,
    rm_preset_for,
    rounded_loads,
    sets_for_kind,
    stored_actions,
    stored_number,
    validate_sets,
    verify,
)
from ._common import require_group_id, resolve_group
from .context import App

MAX_NAME = 60


def _row_by_code(app: App, handle: str | int) -> JsonObject:
    """A template by its `code` (preferred — it survives edits) or its current numeric id."""
    key = str(handle if handle is not None else "").strip()
    for row in app.api.templates():
        if row.get("code") == key or str(row.get("id")) == key:
            return row
    raise ToolError(f"No workout template {key!r}. Call list_my_workouts for current codes.")


def _by_variant(app: App) -> dict[int, JsonObject]:
    out = {}
    for raw in app.api.library():
        for variant in raw.get("actionLibraryList") or []:
            if "id" in variant:
                out[variant["id"]] = raw
    return out


def list_my_workouts(app: App) -> JsonObject:
    """The user's saved custom workout templates. Use a template's `code` with get_workout,
    update_workout, delete_workout or schedule_workout."""
    rows = app.api.templates()
    return {"workouts": [{"id": r.get("id"), "code": r.get("code"), "name": r.get("name"),
                          "exercises": r.get("actionNum"), "durationMinute": r.get("durationMinute")} for r in rows],
            "slots": {"used": len(rows), "limit": None, "left": None},
            "note": "Speediance caps how many custom workouts an account holds, but no known endpoint reports the "
                    "cap. If a create is rejected for being over it, update or delete an existing template — "
                    "never delete one without asking the user."}


def get_workout(app: App, code: str) -> JsonObject:
    """A template's full prescription: exercises in order, each set's reps (or seconds), weight,
    Vita level, side, rest and mode (standard, chain or eccentric; an unknown code stays numeric).
    Weights are in displayUnit. Customize (-1) uses direct weights; positive presets may resolve
    their own loads; a supported RM prescription has per-set rm and the exercise's rm_preset.
    Chain and eccentric overload amounts are not available in the template."""
    row = _row_by_code(app, code)
    detail = app.api.template(row["code"])
    if not detail:
        raise ToolError(f"Speediance returned no detail for template {code!r}.")
    workout = read_template(detail)
    variants = _by_variant(app)
    for exercise in workout["exercises"]:
        raw = variants.get(exercise["actionLibraryId"])
        if raw:
            item = summarize_exercise(raw)
            exercise["groupId"] = item["groupId"]
            exercise["kind"] = item["kind"]
            exercise["sets"] = sets_for_kind(exercise["kind"], exercise["sets"])
            if exercise["kind"] != "reps":
                exercise.pop("rm_preset", None)
        for s in exercise["sets"]:
            s["mode"] = mode_name(s["mode"])
    return {**workout, "displayUnit": app.api.unit}


def get_planned_session(app: App, course_id: Annotated[int, Field(strict=True, gt=0)],
                        type: Annotated[int, Field(strict=True)] | None = None) -> JsonObject:
    """Read ordered exercises and prescribed sets, with weights in displayUnit. Pass the current
    numeric courseId from browse_programs (not courseCode) to read only an official course.
    For a calendar booking, use the `courseId` and explicit calendar `type` (1 or 2 for an
    official course, 4 for AI); see get_calendar's openWith. The AI payload is not live-verified.
    This does not book the course or read completed sets; for templates use get_workout.
    """
    if course_id.__class__ is not int or course_id <= 0:
        raise ToolError("course_id must be a positive integer from browse_programs or get_calendar.")
    if type is not None and (type.__class__ is not int or type not in PLAN_CALENDAR_TYPES):
        raise ToolError("type must be a calendar type: 1, 2 or 4, or omit it for the official catalog.")
    try:
        if type is None:
            plan_type, detail = "course", app.api.course_plan(course_id)
        else:
            plan_type, detail = app.api.calendar_course_plan(course_id, type)
    except PlanNotFound:
        if type is not None:
            raise ToolError(f"Plan {course_id} is unavailable. Use the courseId and type from get_calendar. "
                            "AI plans may require an active Speediance subscription.") from None
        raise ToolError(f"Official course {course_id} is unavailable. Use browse_programs to find its "
                        "current courseId by title or stable courseCode.") from None
    except InvalidCoursePlan as exc:
        raise ToolError(str(exc)) from exc
    actions = course_actions(detail)
    ids = list(dict.fromkeys(gid for action in actions if (gid := group_id(action)) is not None))
    groups = app.api.course_exercise_groups(ids)
    return {**read_course(detail, actions, groups), "planType": plan_type, "displayUnit": app.api.unit}


def _as_int(value: int | float | str, field: str, number: int) -> int:
    try:
        if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
            raise ValueError
        return int(value)
    except (TypeError, ValueError, OverflowError):
        raise ToolError(f"exercises[{number}].{field} must be a whole number.") from None


def _id_alias(exercise: JsonObject, keys: tuple[str, str], number: int, *, zero_missing: bool = False) -> int | None:
    values = [_as_int(exercise[key], key, number) for key in keys if exercise.get(key) is not None]
    if zero_missing:
        values = [value for value in values if value != 0]  # existing name-based callers may use group_id=0
    if len(set(values)) > 1 or any(value <= 0 for value in values):
        raise ToolError(f"exercises[{number}]: {keys[0]} must be a consistent positive ID.")
    return values[0] if values else None


def _completion_csv(value: object, count: int, number: int) -> str | None:
    if value in (None, ""):
        return None
    values = [part.strip() for part in str(value).split(",")]
    if len(values) != count or not all(v.isascii() and v.isdigit() for v in values):
        raise ToolError(f"exercises[{number}].selectCompletionMethod must contain one whole number per set.")
    return ",".join(values)


def _preserved(action: JsonObject, item: LibraryExercise, unit: str) -> JsonObject:
    try:
        if action.get("groupId") not in (None, "", 0, "0", item["groupId"], str(item["groupId"])):
            raise ValueError("stored exercise group contradicts its variant")
        return preserve_action(action, group_id=require_group_id(item), kind=item["kind"], unit=unit)
    except ValueError as exc:
        raise ToolError(f"Can't safely keep '{item['name']}' ({exc}); pass the full exercises list with "
                        "a replacement for this movement instead.") from None


def _resolve_specs(
    app: App, exercises: list[JsonObject], unused: list[JsonObject] | None = None
) -> list[WorkoutMovement]:
    if not isinstance(exercises, list) or not exercises:
        raise ToolError("exercises must be a non-empty list.")
    raw_by_id: dict[int, JsonObject] = {}
    duplicate_ids: set[int] = set()
    variants: dict[str, int] = {}
    for raw in app.api.library():
        gid = exercise_group_id(raw.get("id"))
        if gid is None:
            continue
        if gid in raw_by_id:
            duplicate_ids.add(gid)
        raw_by_id[gid] = raw
        for variant in raw.get("actionLibraryList") or []:
            variants[str(variant.get("id"))] = gid
    specs: list[WorkoutMovement] = []
    for number, exercise in enumerate(exercises, 1):
        if not isinstance(exercise, dict):
            raise ToolError(f"exercises[{number}] must be an object.")
        group_id = _id_alias(exercise, ("group_id", "groupId"), number, zero_missing=True)
        pinned = _id_alias(exercise, ("actionLibraryId", "action_library_id"), number)
        if pinned is not None:
            owner = variants.get(str(pinned))
            if owner is None:
                raise ToolError(f"exercises[{number}].actionLibraryId {pinned} isn't in the exercise library.")
            if group_id is not None and group_id != owner:
                raise ToolError(f"exercises[{number}]: actionLibraryId {pinned} belongs to group_id "
                                f"{owner}, not {group_id}.")
            group_id = owner
        item = resolve_group(app, str(exercise.get("name") or ""), group_id or 0)
        group_id = require_group_id(item)
        if group_id in duplicate_ids:
            raise ToolError(f"Can't safely use group_id {group_id}: multiple library rows have that ID.")
        vid = pinned if pinned is not None else variant_id(raw_by_id.get(group_id) or {})
        if vid is None:
            raise ToolError(f"{item['name']} has no playable variant in the library.")
        raw_rest = exercise.get("rest_seconds")
        rest_seconds = 60 if raw_rest is None else _as_int(raw_rest, "rest_seconds", number)
        if not 0 <= rest_seconds <= 600:
            raise ToolError(f"exercises[{number}].rest_seconds must be 0-600.")
        spec: WorkoutMovement = {
            "groupId": group_id,
            "variantId": vid,
            "name": item["name"],
            "kind": item["kind"],
            "unilateral": item["unilateral"],
        }
        try:
            candidates = []
            if unused:
                candidates = [a for a in unused if (
                    str(a.get("actionLibraryId")) == str(vid) if pinned is not None
                    else variants.get(str(a.get("actionLibraryId"))) == group_id
                )]
            sets = validate_sets(item["kind"], exercise.get("sets"), rest_seconds, unit=app.api.unit,
                                 matching=bool(candidates))
            spec["sets"] = sets
            spec["rmPreset"] = rm_preset_for(sets, exercise.get("rm_preset"))
            spec["selectCompletionMethod"] = _completion_csv(exercise.get("selectCompletionMethod"), len(sets), number)
            matches = [a for a in candidates if matches_prescription(a, spec, exercise)]
            if matches and unused is not None:
                preserved = [_preserved(a, item, app.api.unit) for a in matches]
                if any(a != preserved[0] for a in preserved[1:]):
                    raise ToolError(f"{item['name']}: ambiguous stored movements; can't safely preserve their settings.")
                spec["storedAction"] = preserved[0]
                unused.remove(matches[0])
            elif candidates:
                spec["sets"] = validate_sets(item["kind"], exercise.get("sets"), rest_seconds, unit=app.api.unit)
        except ValueError as exc:
            raise ToolError(f"{item['name']}: {exc}.") from None
        specs.append(spec)
    return specs


def _specs_from_stored(app: App, actions: list[JsonObject]) -> list[WorkoutMovement]:
    variants = {str(key): raw for key, raw in _by_variant(app).items()}
    names = accessory_names(app.api.accessories())
    specs: list[WorkoutMovement] = []
    for action in actions:
        raw = variants.get(str(action.get("actionLibraryId")))
        if raw is None:
            raise ToolError(f"Can't safely keep '{action.get('title', action.get('actionLibraryId'))}' — "
                            "it's no longer in the library. "
                            "Pass the full exercises list instead.")
        item = summarize_exercise(raw, names)
        specs.append({
            "groupId": require_group_id(item),
            "name": item["name"],
            "kind": item["kind"],
            "unilateral": item["unilateral"],
            "storedAction": _preserved(action, item, app.api.unit),
        })
    return specs


def _avoided_flags(app: App, specs: list[WorkoutMovement]) -> JsonObject:
    """Any spec whose groupId the user has marked ⊘avoided, so the caller can tell them."""
    marks = app.memory.marks()
    avoided = [{"groupId": s["groupId"], "name": s["name"], "reason": marks[s["groupId"]]["reason"]}
              for s in specs if marks.get(s["groupId"], {}).get("mark") == "avoided"]
    if not avoided:
        return {}
    names = ", ".join(a["name"] for a in avoided)
    return {"avoidedExercises": avoided,
            "avoidedWarning": f"This workout includes exercises the user marked as avoided: {names}. "
                              "Tell the user."}


def _fact_guard(app: App) -> JsonObject:
    """The user's hard constraints and uncurated legacy facts, so the caller re-checks the workout."""
    digest = app.memory.fact_digest()
    out = {}
    hard = [{"id": f["id"], "text": f["text"], **({"scope": f["scope"]} if f.get("scope") else {})}
            for f in digest["constraints"]["hard"]]
    if hard:
        out["hardConstraints"] = hard
    if digest["legacyUnreviewed"]:
        out["legacyUnreviewed"] = digest["legacyUnreviewed"]
    return out


def _verified(app: App, body: JsonObject, row: JsonObject) -> JsonObject:
    stored = app.api.template(row["code"])
    mismatches = []
    if isinstance(stored, dict):
        compared = False
        for field in ("code", "id"):
            if stored.get(field) not in (None, "") and row.get(field) not in (None, ""):
                compared = True
                if str(stored[field]) != str(row[field]):
                    mismatches.append(f"Saved detail has a different template {field} than the listed row.")
        if not compared:
            mismatches.append("Saved detail has no comparable template id or code.")
    else:
        mismatches.append("Speediance returned no usable template detail after saving.")
    identities_match = not mismatches
    if identities_match:
        try:
            mismatches.extend(verify(body, stored))
        except (AttributeError, TypeError, ValueError):
            mismatches.append("Speediance returned a malformed template prescription after saving.")
    out = {"id": row.get("id"), "code": row.get("code"), "name": row.get("name"),
           "verified": not mismatches, "exercises": len(body["actionLibraryList"])}
    if mismatches:
        out["mismatches"] = mismatches
        out["warning"] = "The saved template doesn't match what was sent — check it in the Speediance app before training."
        try:
            rounding = rounded_loads(body, stored, unit=app.api.unit) if identities_match else []
        except (AttributeError, TypeError, ValueError, OverflowError):
            rounding = []
        if rounding:
            out["roundedLoads"] = rounding
    return out


def _clean_name(name: object) -> str:
    name = str(name or "").strip()
    if not name or len(name) > MAX_NAME:
        raise ToolError(f"name must be 1-{MAX_NAME} characters.")
    return name


def _template_inventory(app: App) -> dict[str, JsonObject]:
    """Snapshot both kinds of identity; an existing code can be issued a new numeric ID."""
    by_id: dict[str, JsonObject] = {}
    codes: set[str] = set()
    for row in app.api.templates(require_list=True):
        raw_id, code = row.get("id"), row.get("code")
        key = str(raw_id).lstrip("0") if isinstance(raw_id, (int, str)) else ""
        if (not key.isascii() or not key.isdecimal() or key in by_id
                or not isinstance(code, str) or not code.strip() or code in codes
                or not isinstance(row.get("name"), str)):
            raise InvalidTemplateList("Speediance returned an invalid workout template list.")
        by_id[key] = row
        codes.add(code)
    return by_id


def create_workout(app: App, name: str, exercises: list[JsonObject]) -> JsonObject:
    """Create a custom workout template. `exercises` is an ordered list of
    {"name": "..." or "group_id": N, "sets": [...], "rest_seconds": 60}. Sets by movement kind:
    reps -> {"reps": 10, "weight": 50}; timed -> {"seconds": 45}; Vita (level) -> {"seconds": 30, "level": 12}.
    Optional per set: "side" 1=left / 2=right (unilateral moves alternate automatically), "rest", and
    "mode": standard (default), chain or eccentric. Dial in overload on the machine.
    Optional per exercise: "actionLibraryId" pins the variant; "selectCompletionMethod" is a CSV
    containing one completion code per set. Keep both when round-tripping get_workout.
    Direct weights are in displayUnit and use Customize; on kg accounts use 0.5 kg steps below 10 kg
    and whole kg from 10 to 100. Alternatively, give a reps set an "rm" (e.g. {"reps": 6, "rm": 8})
    on every set of the movement. An optional weight on an RM set is only a fallback; Speediance
    computes its own load. Timed/Vita sets do not take RM. An optional "rm_preset" picks Gain Muscle
    (1: reps 8-12/RM 9-13), Strength (5: reps 2-8/RM 4-9), or Stamina (3: reps 13-20/RM 15-20).
    Without strength history, Speediance may use the machine minimum. The template is read back
    after saving; verified:false means Speediance
    stored something different — tell the user. Never program a ⊘avoided movement unless asked by name.
    The reply carries the user's hardConstraints and legacyUnreviewed facts when there are any.
    Re-check these against the workout before telling the user it's done."""
    name = _clean_name(name)
    specs = _resolve_specs(app, exercises)
    avoided = _avoided_flags(app, specs)
    try:
        before = _template_inventory(app)
    except InvalidTemplateList as exc:
        raise ToolError(str(exc)) from exc
    before_codes = {r["code"] for r in before.values()}
    body = build_template(name, specs, unit=app.api.unit, device_type=app.api.device_type)
    try:
        app.api.save_template(body)
    except Rejected as exc:
        raise ToolError(f"Speediance rejected the workout: {exc.api_message or f'code {exc.code}'}. "
                        "If your account is at its custom-workout limit, update or delete an existing template "
                        "(ask the user before deleting).") from None
    unconfirmed = ("Speediance accepted the workout but the new template could not be identified — "
                   "check list_my_workouts before retrying, to avoid a duplicate.")
    try:
        after = _template_inventory(app)
    except SpeedianceError as exc:
        raise ToolError(unconfirmed) from exc
    created = [r for key, r in after.items() if key not in before and r["code"] not in before_codes and r["name"] == name]
    if len(created) != 1:
        raise ToolError(unconfirmed)
    return {**_verified(app, body, created[0]), **avoided, **_fact_guard(app)}


def update_workout(
    app: App, template_id: str | int, name: str | None = None, exercises: list[JsonObject] | None = None
) -> JsonObject:
    """Edit a template in place (an edit never uses a new slot). `template_id` is its `code` (preferred)
    or numeric id. Omitted fields keep their current value; `exercises`, when given, replaces the whole
    list (same format as create_workout) — start from get_workout and keep the exact variant and
    completion setting. Unchanged movements retain their stored prescription; changing one can
    discard its prior counterweights (reported in counterweightDropped). Verified by read-back.
    The reply carries the user's hardConstraints and legacyUnreviewed facts when there are any.
    Re-check these against the workout before telling the user it's done."""
    row = _row_by_code(app, template_id)
    detail = app.api.template(row["code"])
    if not isinstance(detail, dict) or not detail:
        raise ToolError(f"Speediance returned no detail for template {template_id!r}.")
    if ((detail.get("id") is not None and str(detail["id"]) != str(row["id"]))
            or (detail.get("code") is not None and detail["code"] != row["code"])):
        raise ToolError("The template changed while it was being read. Fetch it again before updating.")
    try:
        unused = stored_actions(detail)
    except ValueError as exc:
        raise ToolError(f"Can't safely update template {template_id!r}: {exc}.") from None
    if exercises is None and row.get("actionNum") is not None and str(row["actionNum"]) != str(len(unused)):
        raise ToolError("The template detail and list disagree on the number of exercises. Fetch it again before renaming.")
    specs = _specs_from_stored(app, unused) if exercises is None else _resolve_specs(app, exercises, unused)
    avoided = _avoided_flags(app, specs)
    # Only a newly-supplied name is cleaned/validated; an unchanged existing name (possibly
    # longer than MAX_NAME, e.g. from the app) must not block an exercises-only update.
    new_name = _clean_name(name) if name is not None else str(row.get("name") or "")
    # An in-place edit keeps the code but re-inserts the row under a NEW numeric id (verified live
    # 2026-09-27), so a duplicate shows up as a new CODE, not a new id.
    before_codes = {r.get("code") for r in app.api.templates()}
    body = build_template(new_name, specs, unit=app.api.unit, device_type=app.api.device_type, template_id=row["id"])
    for field in ("deviceType", "bgColor"):
        if detail.get(field) is not None:
            body[field] = _as_int(detail[field], field, 0)
    if (exercises is None or not unused and all("storedAction" in s for s in specs)) and detail.get("totalCapacity") is not None:
        total = stored_number(detail["totalCapacity"])
        if total is None:
            raise ToolError("Can't safely update: stored totalCapacity is invalid.")
        body["totalCapacity"] = total
    app.api.save_template(body)
    rows_after = app.api.templates()
    matching = next((r for r in rows_after if r.get("code") == row["code"]), None)
    new_rows = [r for r in rows_after if r.get("code") not in before_codes]

    problems = []
    if matching is None:
        problems.append(f"template {row['code']!r} is no longer listed after the update — it may have "
                        "been replaced.")
    elif matching.get("name") != new_name:
        problems.append(f"name sent {new_name!r} but Speediance shows {matching.get('name')!r}.")
    if new_rows:
        problems.append("Speediance created a new template instead of editing this one (new code "
                        f"{new_rows[0].get('code')}) — check list_my_workouts for a duplicate.")

    # Don't fabricate the name when the row is missing; report the mismatch instead.
    result_row = {"id": matching.get("id") if matching else row["id"], "code": row["code"],
                  "name": matching.get("name") if matching else None}
    out = {**_verified(app, body, result_row), **avoided, **_fact_guard(app)}
    if exercises is not None:
        dropped = [a.get("title") or str(a.get("actionLibraryId")) for a in unused
                   if a.get("counterweight") or a.get("counterweight2")]
        if dropped:
            out["counterweightDropped"] = dropped
    if problems:
        out["verified"] = False
        out["mismatches"] = problems + out.get("mismatches", [])
        out["warning"] = ("The update didn't apply as expected — check list_my_workouts and the "
                          "Speediance app before training.")
    return out


def delete_workout(app: App, template_id: str | int) -> JsonObject:
    """Permanently delete a custom template, by `code` (preferred) or numeric id. Not reversible —
    only when the user asked for it."""
    row = _row_by_code(app, template_id)
    app.api.delete_template(row["id"])
    return {"deleted": True, "code": row["code"], "name": row.get("name")}
