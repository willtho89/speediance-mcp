"""Static checks for consumers of the installed package. Run with mypy."""

from typing import assert_type

from speediance_mcp.models import Exercise, SetLog
from speediance_mcp.server import bind
from speediance_mcp.speediance.muscles import attribute, muscle_index
from speediance_mcp.speediance.parsing import downsample, normalize_session
from speediance_mcp.speediance.writes import validate_sets
from speediance_mcp.tools import health, performance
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
    traces = performance.get_rep_analysis(app, 1)["exercises"][0]["sets"]
    assert_type(traces[0]["left"][0]["watts"], float | None)
    velocity = performance.get_velocity_loss(app, 1)["exercises"][0]["sets"][0]["right"]
    if velocity:
        assert_type(velocity["lossPct"], float | None)
    assert_type(performance.get_strength_balance(app)["comparisons"][0]["gapPct"], float)
    assert_type(health.get_training_load_trend(app)["days"][0]["load"], float | None)
    assert_type(health.get_strength_assessment(app)["regions"]["legs"]["estimated1RM"], float | None)
