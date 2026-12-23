"""The MCP server over one Speediance account."""

from __future__ import annotations

import functools
import inspect
import logging
import typing
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Concatenate

from mcp.server.mcpserver import MCPServer

from . import __version__
from .tools import (
    account,
    calendar,
    coaching,
    exercises,
    health,
    memory_tools,
    offmachine,
    performance,
    sessions,
    workouts,
)
from .tools.context import App
from .tools.errors import translate

INSTRUCTIONS = """\
Speediance MCP (unofficial) manages the user's Speediance Gym Monster training from their real data.

Start every session with check_connection; if it reports connected:false, relay its message and stop.

COACHING MEMORY — curated facts about the user's training that you read and write. Each has a kind:
constraint (hard = never violate, soft = avoid if possible), preference, goal or observation.
- Reads: get_athlete_snapshot (memory.facts) and get_preferences (facts) return ACTIVE facts only, grouped as
  constraints{hard, soft}, preferences, goals, observations (10 most recent) and conflicts.
- Check facts.constraints.hard before building any workout, and never violate one. Honour soft constraints,
  preferences and goals unless the user says otherwise.
- `conflicts` lists pairs of active facts that seem to disagree (a different number, or one negated). Resolve
  each out loud with the user — never pick one silently — then save the winner with supersedes=[the loser's id].
  A fact's scope (e.g. location:tampa-hotel) limits where it applies: facts with different scopes both hold,
  each in its own context, so never supersede a fact with one from another scope.
- When the user states a durable fact, save it with remember_fact (one fact, max 600 characters — split longer
  ones) and tell them. source="user" when they said it directly. Use expires_days only for temporary things.
  Don't store what Speediance already knows (bodyweight, unit) or load numbers (set_preferences(load_anchors)).
- When a fact changes or is corrected, save the new one with supersedes=[old id] instead of adding a second
  version. If remember_fact answers saved=false with a nearMatch, it didn't save: read its `differences` (a
  kind or severity upgrade, a changed number, a negation) and, if the new fact updates the old one, call again
  with supersedes=[that id] — don't drop it. forget_fact archives a fact that no longer applies.
- legacyUnreviewed (counted in legacyToReview) lists facts from the old free-form store that haven't been
  curated. They may still bind: treat injury ones as hard constraints until curated. Curate them promptly with
  the user (list_facts(include_archived=true) shows them with legacy=true): re-save the ones that still hold
  with the right kind/category via import_facts (dry_run first) or remember_fact with supersedes=[legacy id],
  and forget_fact the rest. A legacy fact over 600 characters can be split into several pieces that each list
  supersedes=[legacy id], in ONE import_facts call.
- create_workout/update_workout replies repeat hardConstraints and legacyUnreviewed: re-check the workout
  against them before telling the user it's done.

EXERCISE MARKS — ★preferred and ⊘avoided movements:
- Lean toward preferred ones. NEVER put an avoided movement in a workout unless the user asks for it by name.
  list_exercises already hides avoided ones.
- When the user makes a lasting per-exercise preference clear, record it with mark_exercise. An avoided mark
  can carry a short `reason` (e.g. "left shoulder") — it's shared with the user's companion web app.
  create_workout/update_workout flag any avoided exercise you did include in their reply — tell the user.

TEMPLATES — accounts hold a limited number of custom workouts. Prefer update_workout over creating new
ones, and never delete a template to make room without asking. After create/update, check `verified`.
Use update_workout_weights for weight-only edits. Preview first. Never switch presets without explicit
permission. Check hardConstraints, legacyUnreviewed and avoidedExercises before saving.

OFFICIAL COURSES — browse_programs(courses_only=true) lists the device's courses without a search term.
Continue with offset=courseNextOffset until null. Check scheduleWarning before comparing programs.
Use a program's schedule or course results to get the current numeric courseId for get_planned_session.
No booking is needed. The stable courseCode is not the numeric ID or a custom template code.

OFF-MACHINE TRAINING — work done away from the Gym Monster (hotel gyms, free weights, travel):
- When the user describes training that did NOT happen on the machine, record it with
  log_off_machine_workout. Speediance's own manual entry (which they add in the app) already makes the
  day count towards their streak, days trained, minutes and calories, but it stores NO exercises and
  none can be written to it — so this tool is the only way that work reaches volume by muscle and
  personal bests. Backdating is fine, so a whole trip can be caught up in one call.
- get_session_detail on a manual session returns those exercises, and exerciseSource says whether they
  came from this log. When it says "none", offer to record what they did.
- get_muscle_balance already includes them, and reports offMachineDays/offMachineSets separately: they
  are real training, but not sessions the machine recorded. Never describe them as machine work.
- delete_off_machine_day only touches our log, never Speediance. Ask the user before calling it.

UNITS — every weight is already in the account's displayUnit. Never convert.
"""

type Tool = Callable[Concatenate[App, ...], Mapping[str, object]]

STRUCTURED_TOOLS: tuple[Tool, ...] = (
    sessions.get_weekly_training_summary,
    performance.get_rep_analysis, performance.get_velocity_loss, performance.get_strength_balance,
    health.get_training_load_trend, health.get_strength_assessment,
)

TOOLS: tuple[Tool, ...] = (
    account.check_connection,
    sessions.get_calendar, sessions.get_session_detail, sessions.get_heart_rate, sessions.get_training_stats,
    *STRUCTURED_TOOLS,
    coaching.get_athlete_snapshot, coaching.get_strength_profile, coaching.compare_sessions, coaching.suggest_load,
    coaching.get_muscle_balance,
    health.get_recovery, health.get_readiness_trend, health.get_body_metrics,
    exercises.list_exercises, exercises.get_exercise, exercises.mark_exercise, exercises.list_accessories,
    exercises.get_exercise_history,
    workouts.list_my_workouts, workouts.get_workout, workouts.create_workout, workouts.update_workout,
    workouts.update_workout_weights, workouts.delete_workout, workouts.get_planned_session,
    calendar.schedule_workout, calendar.unschedule_workout, calendar.browse_programs,
    memory_tools.get_preferences, memory_tools.set_preferences, memory_tools.remember_fact, memory_tools.forget_fact,
    memory_tools.list_facts, memory_tools.import_facts,
    offmachine.log_off_machine_workout, offmachine.get_off_machine_log,
    offmachine.delete_off_machine_day,
)


def bind[**P, R](fn: Callable[Concatenate[App, P], R], app: App) -> Callable[P, R]:
    """Expose `fn(app, **kwargs)` as a tool without its `app` parameter; translate errors."""
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return fn(app, *args, **kwargs)
        except Exception as exc:
            raise translate(exc, app) from exc

    # Resolve string annotations (PEP 563) in the tool module's namespace, so aliases such as
    # Annotated[..., Field(strict=True)] survive being re-homed on this wrapper.
    hints = typing.get_type_hints(fn, include_extras=True)
    params = [p.replace(annotation=hints.get(p.name, p.annotation)) for p in list(signature.parameters.values())[1:]]
    public = signature.replace(parameters=params, return_annotation=hints.get("return", signature.return_annotation))
    setattr(wrapper, "__signature__", public)
    wrapper.__annotations__ = {k: v for k, v in hints.items() if k != "app"}
    del wrapper.__wrapped__
    return wrapper


def build_server(app: App, *, allowed_tools: Iterable[str] | None = None, **mcp_kwargs: Any) -> MCPServer[object]:
    # Keep per-request URLs (and their query strings) out of the MCP client's logs.
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    selected = None if allowed_tools is None else frozenset(allowed_tools)
    if selected is not None and (not selected or selected - {fn.__name__ for fn in TOOLS}):
        raise ValueError("Tool allowlist must contain at least one tool and only supported tool names.")
    instructions = INSTRUCTIONS if selected is None else "Only use the Speediance tools exposed by this instance."
    server: MCPServer[object] = MCPServer(name="speediance", instructions=instructions, version=__version__, **mcp_kwargs)
    for fn in TOOLS:
        if selected is None or fn.__name__ in selected:
            # Adding type hints would otherwise change legacy JSON text replies into
            # structured results. Opt in only for tools introduced with an output schema.
            server.tool(structured_output=fn in STRUCTURED_TOOLS)(bind(fn, app))
    return server
