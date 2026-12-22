"""Weekly history summaries, including the public MCP interface."""

import asyncio
import json
import unittest

from mcp.server.mcpserver.exceptions import ToolError

from speediance_mcp.server import bind, build_server
from speediance_mcp.tools import sessions
from tests import fixtures as fx
from tests.helpers import make_app


class TestWeeklySummary(unittest.TestCase):
    def test_calendar_boundaries_empty_weeks_and_imports(self):
        rows = [
            {"startTime": "2026-08-31 06:00:00", "trainingId": 4, "trainingTime": 120},
            {"startTime": "2026-08-30 23:59:59", "trainingId": 1, "trainingTime": 65, "totalCapacity": 12.5},
            {"startTime": "2026-08-30 06:00:00", "trainingId": 2, "trainingTime": 85, "totalCapacity": 13},
            {"startTime": "2026-08-24 00:00:00", "trainingId": 3, "trainingTime": 60, "type": 10},
            {"startTime": "2026-08-25", "trainingId": 5, "belongUserHealth": 1, "trainingTime": 3600},
            {"startTime": "2026-08-26", "trainingTime": 1500, "totalCapacity": 1000},
            {"startTime": "2026-08-16", "trainingId": 6},
            {"startTime": "2026-09-01", "trainingId": 7},
            {"startTime": "invalid", "trainingId": 8},
            {"startTime": 20260831, "trainingId": 9},
            None,
        ]
        app, fake = make_app(self, {("GET", fx.HISTORY_PATH): rows})
        result = sessions.get_weekly_training_summary(app, weeks=3)
        self.assertEqual(len(fake.requests), 1)
        (request,) = fake.calls("GET", fx.HISTORY_PATH)
        self.assertEqual(dict(request.url.params), {"startDate": "2026-08-17", "endDate": "2026-08-31"})
        self.assertEqual(result["displayUnit"], "lb")
        self.assertEqual(
            result["weeks"],
            [
                {
                    "start": "2026-08-17",
                    "end": "2026-08-23",
                    "sessions": 0,
                    "trainingDays": 0,
                    "trainingMinutes": 0,
                    "volume": 0,
                    "manualSessions": 0,
                    "phoneActivities": 0,
                },
                {
                    "start": "2026-08-24",
                    "end": "2026-08-30",
                    "sessions": 3,
                    "trainingDays": 2,
                    "trainingMinutes": 4,
                    "volume": 25.5,
                    "manualSessions": 1,
                    "phoneActivities": 2,
                },
                {
                    "start": "2026-08-31",
                    "end": "2026-08-31",
                    "sessions": 1,
                    "trainingDays": 1,
                    "trainingMinutes": 2,
                    "volume": 0,
                    "manualSessions": 0,
                    "phoneActivities": 0,
                },
            ],
        )

    def test_normalizes_weekly_metrics_before_rounding_the_totals(self):
        rows = [
            {"startTime": "2026-08-31", "trainingId": 1, "trainingTime": " 3.04e1 ", "totalCapacity": "6.253"},
            {"startTime": "2026-08-31", "trainingId": 2, "trainingTime": 30.4, "totalCapacity": 6.253},
            {"startTime": "2026-08-31", "trainingId": 3, "trainingTime": None, "totalCapacity": None},
            {"startTime": "2026-08-31", "trainingId": 4},
        ]
        app, _ = make_app(self, {("GET", fx.HISTORY_PATH): rows})
        (week,) = sessions.get_weekly_training_summary(app, weeks=1)["weeks"]
        self.assertEqual((week["sessions"], week["trainingMinutes"], week["volume"]), (4, 1, 12.51))

    def test_rejects_invalid_weekly_metrics_in_counted_sessions(self):
        invalid = (True, False, -1, "-0.1", "-1e-9999", "", "bad", [], {}, "NaN", "inf", "-inf", "1e9999", 10**400)
        for field in ("trainingTime", "totalCapacity"):
            for value in invalid:
                with self.subTest(field=field, value=value):
                    rows = [{"startTime": "2026-08-31", "trainingId": 1, field: value}]
                    app, _ = make_app(self, {("GET", fx.HISTORY_PATH): rows})
                    with self.assertRaisesRegex(ToolError, field):
                        sessions.get_weekly_training_summary(app, weeks=1)

    def test_rejects_weekly_sum_overflow_for_either_metric(self):
        for field in ("trainingTime", "totalCapacity"):
            with self.subTest(field=field):
                rows = [{"startTime": "2026-08-31", "trainingId": i, field: 1e308} for i in (1, 2)]
                app, _ = make_app(self, {("GET", fx.HISTORY_PATH): rows})
                with self.assertRaisesRegex(ToolError, field):
                    sessions.get_weekly_training_summary(app, weeks=1)

    def test_invalid_metrics_on_phone_imports_do_not_affect_weekly_totals(self):
        rows = [
            {"startTime": "2026-08-31", "trainingId": 1, "trainingTime": 90, "totalCapacity": 3},
            {"startTime": "2026-08-31", "trainingId": 2, "belongUserHealth": 1,
             "trainingTime": True, "totalCapacity": "NaN"},
            {"startTime": "2026-08-31", "trainingTime": "bad", "totalCapacity": -3},
        ]
        app, _ = make_app(self, {("GET", fx.HISTORY_PATH): rows})
        (week,) = sessions.get_weekly_training_summary(app, weeks=1)["weeks"]
        self.assertEqual((week["sessions"], week["phoneActivities"], week["trainingMinutes"], week["volume"]),
                         (1, 2, 2, 3))

    def test_nonempty_unusable_history_is_an_error_not_an_empty_week(self):
        invalid_dates = [{"startTime": "not a date"}, {"startTime": 20260831}, {"startTime": "2026-02-30"}]
        for rows in ([None], invalid_dates, [None, *invalid_dates]):
            with self.subTest(rows=rows):
                app, _ = make_app(self, {("GET", fx.HISTORY_PATH): rows})
                tool = bind(sessions.get_weekly_training_summary, app)
                with self.assertRaisesRegex(ToolError, "unusable training history"):
                    tool(weeks=1)

    def test_no_in_range_history_still_returns_empty_weeks(self):
        for rows in ([], [{"startTime": "2026-09-01", "trainingId": 1}, {"startTime": "invalid"}]):
            with self.subTest(rows=rows):
                app, _ = make_app(self, {("GET", fx.HISTORY_PATH): rows})
                (week,) = sessions.get_weekly_training_summary(app, weeks=1)["weeks"]
                self.assertEqual(week, {
                    "start": "2026-08-31", "end": "2026-08-31", "sessions": 0, "trainingDays": 0,
                    "trainingMinutes": 0, "volume": 0, "manualSessions": 0, "phoneActivities": 0,
                })

    def test_invalid_span_does_not_contact_speediance(self):
        app, fake = make_app(self)
        for weeks in (0, 53, True, 2.5):
            with self.subTest(weeks=weeks), self.assertRaises(ToolError):
                sessions.get_weekly_training_summary(app, weeks=weeks)
        self.assertFalse(fake.requests)

    def test_mcp_default_and_explicit_allowlist(self):
        app, _ = make_app(self)
        name = "get_weekly_training_summary"
        server = build_server(app, allowed_tools=[name])
        result = asyncio.run(server.call_tool(name, {}))
        weeks = json.loads(result.content[0].text)["weeks"]
        self.assertEqual(len(weeks), 4)
        self.assertEqual([week["sessions"] for week in weeks], [1, 1, 1, 0])
        self.assertEqual([week["phoneActivities"] for week in weeks], [0, 1, 0, 0])
