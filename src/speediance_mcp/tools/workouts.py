from __future__ import annotations

import hashlib
import json
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field

from ..library import accessory_names, exercise_group_id, summarize_exercise, variant_id
from ..models import JsonObject, LibraryExercise
from ..speediance.api import PLAN_CALENDAR_TYPES, InvalidCoursePlan, PlanNotFound
from ..speediance.client import AuthExpired, Rejected, SpeedianceError
from ..speediance.course import course_actions, group_id, read_course
from ..speediance.writes import (
    ACTION_WRITE_FIELDS,
    WorkoutMovement,
    build_template,
    change_weights,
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
from ._template_identity import (
    CHECK_BEFORE_RETRY,
    REFRESH_TEMPLATES,
    TemplateHandle,
    TemplateRow,
    identity_is_unique,
    matching_device,
    pin_template_scope,
    positive_id,
    select_template,
    template_pair,
    template_rows,
    template_write_error,
    valid_code,
)
from .context import App

MAX_NAME = 60


def _by_variant(app: App) -> dict[int, JsonObject]:
    out = {}
    for raw in app.api.library():
        for variant in raw.get("actionLibraryList") or []:
            if "id" in variant:
                out[variant["id"]] = raw
    return out


def list_my_workouts(app: App) -> JsonObject:
    """The user's saved custom workout templates. Use a template's `code` with get_workout,
    update_workout, update_workout_weights, delete_workout or schedule_workout."""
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
    row = select_template(app, code)
    detail = app.api.template(row["code"])
    problems = _detail_identity_problems(detail, row, app.api.device_type)
    if problems or detail is None:
        raise ToolError(" ".join(problems))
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


def _detail_identity_problems(detail: object, row: TemplateRow, device_type: int) -> list[str]:
    if not isinstance(detail, dict) or not detail:
        return ["Speediance returned no detail for the listed template."]
    if "id" not in detail and "code" not in detail:
        return ["Template detail has no comparable id or code."]
    expected_id, expected_code = template_pair(row)
    problems = []
    if "id" in detail and positive_id(detail["id"]) != expected_id:
        problems.append("Template detail has an invalid or conflicting id.")
    if "code" in detail and (not valid_code(detail["code"]) or detail["code"] != expected_code):
        problems.append("Template detail has an invalid or conflicting code.")
    if not matching_device(detail, device_type):
        problems.append("Template detail has an invalid or conflicting device type.")
    return problems


def _template_result(body: JsonObject, row: TemplateRow) -> JsonObject:
    return {"id": row["id"], "code": row["code"], "name": row.get("name"),
            "exercises": len(body["actionLibraryList"])}


def _receipt_matches(receipt: object, row: TemplateRow, device_type: int, *, previous_id: int | None = None) -> bool:
    if not isinstance(receipt, dict):
        return True  # Non-identifying acknowledgement; verification still requires readback.
    template_id, code = template_pair(row)
    allowed_ids = {template_id} if previous_id is None else {template_id, previous_id}
    return (matching_device(receipt, device_type)
            and ("id" not in receipt or positive_id(receipt["id"]) in allowed_ids)
            and ("code" not in receipt or receipt["code"] == code))


def _verified(
    app: App, body: JsonObject, row: TemplateRow, *, preserve: bool = False,
    preserved_exercises: frozenset[int] = frozenset(),
) -> JsonObject:
    try:
        stored = app.api.template(row["code"])
        mismatches = _detail_identity_problems(stored, row, app.api.device_type)
    except SpeedianceError:
        stored = None
        mismatches = ["Could not read the template detail after saving."]
    identities_match = not mismatches
    if identities_match:
        actions = stored.get("actionLibraryList") if stored is not None else None
        if preserve and stored is not None and isinstance(actions, list):
            count = len(actions)
            for source, reported in (("list", row["actionNum"]), ("detail", stored.get("actionNum"))):
                if reported is not None and str(reported) != str(count):
                    mismatches.append(f"Template {source} actionNum is {reported!r}, but read-back has {count} exercises.")
        try:
            mismatches.extend(verify(body, stored, preserve=preserve, preserved_exercises=preserved_exercises))
        except (AttributeError, TypeError, ValueError):
            mismatches.append("Speediance returned a malformed template prescription after saving.")
    out = {**_template_result(body, row), "verified": not mismatches}
    if mismatches:
        out["mismatches"] = mismatches
        out["warning"] = ("The saved template could not be verified — check it in the Speediance app "
                          "before retrying or training.")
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


@pin_template_scope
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
    body = build_template(name, specs, unit=app.api.unit, device_type=app.api.device_type)
    baseline = template_rows(app, for_creation=True)
    before_ids, before_codes = {int(r["id"]) for r in baseline}, {r["code"] for r in baseline}
    try:
        receipt = app.api.save_template(body)
    except Rejected as exc:
        raise ToolError(f"Speediance rejected the workout: {exc.api_message or f'code {exc.code}'}. "
                        "If your account is at its custom-workout limit, update or delete an existing template "
                        f"(ask the user before deleting). {CHECK_BEFORE_RETRY}") from None
    except SpeedianceError as exc:
        raise template_write_error(app, exc) from exc
    unconfirmed = ("Could not identify one new workout template after saving. "
                   "Please check list_my_workouts before retrying, to avoid a duplicate.")
    try:
        rows_after = template_rows(app, for_creation=True)
    except (SpeedianceError, ToolError) as exc:
        raise ToolError(unconfirmed) from exc
    # An edit can change an id while keeping its code, so both identities must be new.
    created = [r for r in rows_after if r["code"] not in before_codes and r.get("name") == name]
    if len(created) != 1 or int(created[0]["id"]) in before_ids:
        raise ToolError(unconfirmed)
    if not _receipt_matches(receipt, created[0], app.api.device_type):
        raise ToolError(f"The save receipt does not match the new workout template. {CHECK_BEFORE_RETRY}")
    return {**_verified(app, body, created[0]), **avoided, **_fact_guard(app)}


def _check_preserved_exercise_count(row: TemplateRow, count: int) -> None:
    reported = row["actionNum"]
    if reported is not None and str(reported) != str(count):
        raise ToolError("The template detail and list disagree on the number of exercises. Fetch it again before editing.")


def _read_for_update(app: App, template_id: TemplateHandle) -> tuple[TemplateRow, JsonObject, list[JsonObject]]:
    row = select_template(app, template_id)
    try:
        detail = app.api.template(row["code"])
    except AuthExpired:
        raise
    except SpeedianceError as exc:
        raise ToolError(f"Could not read the workout template detail. {REFRESH_TEMPLATES}") from exc
    problems = _detail_identity_problems(detail, row, app.api.device_type)
    if problems or detail is None:
        raise ToolError(f"{' '.join(problems)} {REFRESH_TEMPLATES}")
    try:
        unused = stored_actions(detail)
    except ValueError as exc:
        raise ToolError(f"Can't safely update template {template_id!r}: {exc}.") from None
    return row, detail, unused


def _save_update(
    app: App, template_id: TemplateHandle, row: TemplateRow, body: JsonObject, *,
    keep_name: bool, preserved_count: int | None, snapshot: JsonObject | None = None,
    preserved_exercises: frozenset[int] = frozenset(),
) -> JsonObject:
    new_name = body["name"]
    latest = template_rows(app)
    latest_row = select_template(app, template_id, rows=latest)
    if template_pair(latest_row) != template_pair(row):
        raise ToolError(f"The template changed while it was being read. {REFRESH_TEMPLATES}")
    if keep_name and latest_row["name"] != new_name:
        raise ToolError(f"The template name changed or is no longer usable. {REFRESH_TEMPLATES}")
    if preserved_count is not None:
        _check_preserved_exercise_count(latest_row, preserved_count)
    if snapshot is not None:
        fresh = app.api.template(row["code"])
        # Compare the JSON representation so Python's 1 == True cannot hide a type change.
        if (fresh is None or _detail_identity_problems(fresh, row, app.api.device_type)
                or json.dumps(_weight_snapshot(fresh), sort_keys=True) != json.dumps(snapshot, sort_keys=True)):
            raise ToolError("The template changed before saving. Preview the weights again.")
    before_codes = {r["code"] for r in latest}
    try:
        receipt = app.api.save_template(body)
    except SpeedianceError as exc:
        raise template_write_error(app, exc) from exc

    # Edits may reissue the numeric id under the same stable code. Do not query
    # detail if there is no uniquely identified row in the new list.
    problems = []
    matching = None
    try:
        rows_after = template_rows(app)
    except (SpeedianceError, ToolError):
        problems.append("Could not read a valid template list after the update.")
    else:
        # This is an exact stable code from the pinned pair, not a caller's overloaded handle.
        matches = [r for r in rows_after if r["code"] == row["code"]]
        if not matches:
            problems.append(f"Template {row['code']!r} is no longer listed after the update.")
        elif len(matches) != 1 or not identity_is_unique(matches[0], rows_after):
            problems.append(f"Template {row['code']!r} is ambiguous after the update.")
        else:
            matching = matches[0]
            if matching.get("name") != new_name:
                problems.append(f"name sent {new_name!r} but Speediance shows {matching.get('name')!r}.")
        if any(r["code"] not in before_codes for r in rows_after):
            problems.append("A new template appeared during the update — check list_my_workouts for a duplicate.")

    if matching is not None and not _receipt_matches(receipt, matching, app.api.device_type, previous_id=body["id"]):
        problems.append("The save receipt does not match the updated workout template.")
        matching = None
    out: JsonObject = (
        _verified(app, body, matching, preserve=snapshot is not None, preserved_exercises=preserved_exercises)
        if matching is not None else {**_template_result(body, row), "name": None}
    )
    if problems:
        out["verified"] = False
        out["mismatches"] = problems + out.get("mismatches", [])
        out["warning"] = ("The update didn't apply as expected — check list_my_workouts and the "
                          "Speediance app before retrying or training.")
    return out


@pin_template_scope
def update_workout(
    app: App, template_id: TemplateHandle, name: str | None = None, exercises: list[JsonObject] | None = None,
) -> JsonObject:
    """Edit a template in place (an edit never uses a new slot). `template_id` is its `code` (preferred)
    or numeric id. Omitted fields keep their current value; `exercises`, when given, replaces the whole
    list (same format as create_workout) — start from get_workout and keep the exact variant and
    completion setting. Unchanged movements retain their stored prescription; changing one can
    discard its prior counterweights (reported in counterweightDropped). Verified by read-back.
    For weight changes alone use update_workout_weights.
    The reply carries the user's hardConstraints and legacyUnreviewed facts when there are any.
    Re-check these against the workout before telling the user it's done."""
    row, detail, unused = _read_for_update(app, template_id)
    if exercises is None:
        _check_preserved_exercise_count(row, len(unused))
    specs = _specs_from_stored(app, unused) if exercises is None else _resolve_specs(app, exercises, unused)
    avoided = _avoided_flags(app, specs)
    if name is None:
        # Preserve the stored string verbatim, even when it exceeds MAX_NAME.
        new_name = row["name"]
        if new_name is None or not new_name.strip():
            raise ToolError(f"The template has no usable name to preserve. {REFRESH_TEMPLATES}")
    else:
        new_name = _clean_name(name)
    body = build_template(new_name, specs, unit=app.api.unit, device_type=app.api.device_type, template_id=row["id"])
    if detail.get("bgColor") is not None:
        body["bgColor"] = _as_int(detail["bgColor"], "bgColor", 0)
    if (exercises is None or not unused and all("storedAction" in s for s in specs)) and detail.get("totalCapacity") is not None:
        total = stored_number(detail["totalCapacity"])
        if total is None:
            raise ToolError("Can't safely update: stored totalCapacity is invalid.")
        body["totalCapacity"] = total

    # Match the order of the outgoing action list, including any moved exercises.
    preserved_exercises = frozenset(i for i, spec in enumerate(specs, 1) if "storedAction" in spec)
    result = _save_update(app, template_id, row, body, keep_name=name is None,
                          preserved_count=len(unused) if exercises is None else None,
                          preserved_exercises=preserved_exercises)
    out = {**result, **avoided, **_fact_guard(app)}
    if exercises is not None:
        dropped = [a.get("title") or str(a.get("actionLibraryId")) for a in unused
                   if a.get("counterweight") or a.get("counterweight2")]
        if dropped:
            out["counterweightDropped"] = dropped
    return out


class WeightChange(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    exercise: int = Field(gt=0, description="1-based position in get_workout")
    actionLibraryId: int = Field(gt=0, description="Exact variant from that position")
    weights: list[float | None] = Field(min_length=1, description="One load per set, null keeps that set")
    switch_to_customize: bool = False


def _weight_snapshot(detail: JsonObject) -> JsonObject:
    """Compare the prescription, not volatile catalog metadata such as media URLs."""
    fields = ("id", "code", "name", "deviceType", "bgColor", "totalCapacity", "actionNum", "updateTime", "version")
    snapshot = {k: detail.get(k) for k in fields}
    snapshot["actions"] = [{k: a[k] for k in ("sort", *ACTION_WRITE_FIELDS) if k in a}
                           for a in stored_actions(detail)]
    return snapshot


@pin_template_scope
def update_workout_weights(
    app: App, template_id: TemplateHandle, unit: Literal["kg", "lb"], changes: list[WeightChange],
    dry_run: Annotated[bool, Field(strict=True)] = True, preview_token: str | None = None,
) -> JsonObject:
    """Preview or apply direct set weights to a saved template. Never books or cancels a session.
    Use get_workout's displayUnit and 1-based exercise order. Example changes:
    [{"exercise": 2, "actionLibraryId": 3210, "weights": [20, null, 22]}]. Omit untouched movements.
    Positive presets may override loads. Only with explicit permission, set switch_to_customize=true
    for each movement to convert and supply ALL its weights. RM targets cannot be converted.
    Inspect changes and constraints before applying. To save, repeat with dry_run=false and the returned
    preview_token. Speediance saves the full template. Check verified after saving. On failure check
    the app before retrying. Do not fall back to replacing exercises via update_workout."""
    if not changes or unit != app.api.unit:
        raise ToolError("Supply weight changes and the account's displayUnit from get_workout.")
    row, detail, actions = _read_for_update(app, template_id)
    _check_preserved_exercise_count(row, len(actions))
    if detail.get("actionNum") is not None and str(detail["actionNum"]) != str(len(actions)):
        raise ToolError("Inconsistent exercise count in template detail.")
    name = row["name"]
    if not name or not name.strip() or detail.get("name", name) != name:
        raise ToolError("Cannot preserve a missing or conflicting template name.")
    if any(type(a.get("sort")) is not int for a in actions) or len({a["sort"] for a in actions}) != len(actions):
        raise ToolError("Missing or ambiguous exercise order. Check the template in Speediance.")
    try:
        specs = _specs_from_stored(app, actions)
    except ToolError as exc:
        # A full replacement would defeat the preservation guarantee of this tool.
        raise ToolError("Cannot preserve the full prescription. Check the template in Speediance.") from exc
    seen: set[int] = set()
    edits = []
    for change in changes:
        pos = change.exercise
        if pos in seen or not 1 <= pos <= len(specs):
            raise ToolError(f"Duplicate or out-of-range exercise position {pos}.")
        seen.add(pos)
        spec = specs[pos - 1]
        action = spec["storedAction"]
        if positive_id(action.get("actionLibraryId")) != change.actionLibraryId:
            raise ToolError(f"Exercise {pos} has a different actionLibraryId. Refresh get_workout.")
        before = action.copy()
        try:
            changed = change_weights(spec, change.weights, unit=unit, switch_to_customize=change.switch_to_customize)
        except ValueError as exc:
            raise ToolError(f"Exercise {pos} ({spec['name']}): {exc}.") from None
        if changed:
            edits.append({"exercise": pos, "actionLibraryId": change.actionLibraryId, "name": spec["name"],
                          "before": [float(x) for x in str(before["weights"]).split(",")],
                          "after": [float(x) for x in str(action["weights"]).split(",")],
                          "presetBefore": before["templatePresetId"], "presetAfter": action["templatePresetId"]})

    body = build_template(name, specs, unit=unit, device_type=app.api.device_type, template_id=row["id"])
    if detail.get("bgColor") is not None:
        body["bgColor"] = _as_int(detail["bgColor"], "bgColor", 0)
    snapshot = _weight_snapshot(detail)
    creds = app.api.client.creds
    if creds is None:
        raise ToolError(app.login_hint)
    payload = json.dumps([creds.region, creds.user_id, row["code"], unit, snapshot, body],
                         sort_keys=True, allow_nan=False)
    token = hashlib.sha256(payload.encode()).hexdigest()
    info = {"displayUnit": unit, "changes": edits, "dry_run": dry_run, **_avoided_flags(app, specs), **_fact_guard(app)}
    if dry_run:
        return {**_template_result(body, row), **info, "saved": False, "preview_token": token}
    if dry_run is not False or preview_token != token:
        raise ToolError("Missing or stale preview_token. Preview the current template and requested weights again.")
    if not edits:
        return {**_template_result(body, row), **info, "saved": False, "verified": True}
    result = _save_update(app, template_id, row, body, keep_name=True, preserved_count=len(actions), snapshot=snapshot)
    return {**result, **info, "saved": True if result["verified"] else None}


@pin_template_scope
def delete_workout(app: App, template_id: TemplateHandle) -> JsonObject:
    """Permanently delete a custom template, by `code` (preferred) or numeric id. Not reversible —
    only when the user asked for it."""
    row = select_template(app, template_id)
    selected_id, code = template_pair(row)
    try:
        app.api.delete_template(selected_id)
    except SpeedianceError as exc:
        raise template_write_error(app, exc) from exc
    try:
        rows_after = template_rows(app)
    except (SpeedianceError, ToolError) as exc:
        raise ToolError(f"Could not read a valid template list after deleting. {CHECK_BEFORE_RETRY}") from exc
    if any(int(r["id"]) == selected_id or r["code"] == code for r in rows_after):
        raise ToolError(f"The deleted template's id or code is still listed. {CHECK_BEFORE_RETRY}")
    return {"deleted": True, "code": row["code"], "name": row.get("name")}
