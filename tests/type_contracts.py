"""Static checks for consumers of the installed package. Run with mypy."""

from typing import assert_type

from speediance_mcp.models import Exercise, SetLog
from speediance_mcp.server import bind
from speediance_mcp.speediance.muscles import attribute, muscle_index
from speediance_mcp.speediance.parsing import downsample, normalize_session
from speediance_mcp.speediance.writes import validate_sets
from speediance_mcp.tools.context import App
from speediance_mcp.tools.sessions import get_training_stats, get_weekly_training_summary


def check_contracts(app: App, payload: object) -> None:
    exercises = normalize_session("freeTraining", payload)["exercises"]
    assert_type(exercises, list[Exercise])
    assert_type(exercises[0]["setLog"], list[SetLog])
    assert_type(exercises[0]["topWeight"], float | None)
    assert_type(downsample([1, 2, 3], 2), list[int])
    assert_type(attribute(exercises, muscle_index([]))["byMuscle"], dict[str, float])
    sets = validate_sets("reps", [{"reps": 5, "weight": 20}])
    assert_type(sets[0]["rest"], int)
    assert_type(sets[0]["side"], int | None)
    assert_type(app.memory.preferences()["load_anchors"], dict[str, float])
    stats = get_training_stats(app, "2026-01-01", "2026-01-07")
    assert_type(stats["sessions"], int)
    bound = bind(get_training_stats, app)
    assert_type(bound(start="2026-01-01", end="2026-01-07")["sessions"], int)
    assert_type(get_weekly_training_summary(app)["weeks"][0]["volume"], float)
