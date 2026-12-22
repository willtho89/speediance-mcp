"""Synthetic load and strength reports. Only explicit calls read either feed."""

import unittest
from dataclasses import replace

from mcp.server.mcpserver.exceptions import ToolError

from speediance_mcp.speediance.client import AuthExpired, SpeedianceError
from speediance_mcp.tools import coaching, health
from tests import fixtures as fx
from tests.helpers import CREDS, api_error, make_app

LOAD = "/api/mobile/userHealth/trainingLoad/dateRange"
SCORE = "/api/app/strengthScore/summary"


class TestTrainingLoad(unittest.TestCase):
    def test_inclusive_range_keeps_gaps_and_zero_distinct(self):
        rows = [
            {"dateStr": "2026-08-31", "trainingLoadValue": "20", "trainingLoadUnit": "TRIMP",
             "recommendMin": 10, "recommendMax": 20, "trainingCount": 1},
            {"dateStr": "2026-08-25", "trainingLoadValue": 0, "recommendMin": 5, "recommendMax": 30},
            {"dateStr": "2026-08-27", "trainingLoadValue": 45, "recommendMin": 5, "recommendMax": 30},
            {"dateStr": "2026-08-28", "trainingLoadValue": "nan", "recommendMin": 10, "recommendMax": 20},
            {"dateStr": "2026-08-29", "trainingLoadValue": 16, "recommendMin": 12, "recommendMax": 0},
            {"dateStr": "2026-08-24", "trainingLoadValue": 100},
        ]
        app, fake = make_app(self, {("GET", LOAD): rows})
        report = health.get_training_load_trend(app, days=7)
        (request,) = fake.requests
        self.assertEqual(dict(request.url.params), {"startDate": "2026-08-25", "endDate": "2026-08-31"})
        days = report["days"]
        self.assertEqual(len(days), 7)
        self.assertEqual([d["date"] for d in days], [f"2026-08-{day}" for day in range(25, 32)])
        self.assertEqual([d["load"] for d in days], [0, None, 45, None, 16, None, 20])
        self.assertEqual([d["status"] for d in days], ["below", None, "above", None, None, None, "within"])
        self.assertEqual(days[-1]["unit"], "TRIMP")
        self.assertEqual(days[-1]["trainingCount"], 1)
        self.assertEqual(report["daysWithData"], 4)

    def test_default_and_longest_empty_window(self):
        app, _ = make_app(self, {("GET", LOAD): None})
        self.assertEqual(len(health.get_training_load_trend(app)["days"]), 28)
        report = health.get_training_load_trend(app, days=90)
        self.assertEqual(report["daysWithData"], 0)
        self.assertEqual(len(report["days"]), 90)

    def test_invalid_span_before_request(self):
        app, fake = make_app(self)
        for days in (0, 91, True, 2.5):
            with self.subTest(days=days), self.assertRaises(ToolError):
                health.get_training_load_trend(app, days=days)
        self.assertFalse(fake.requests)

    def test_malformed_feed_and_failure_are_not_rest_days(self):
        for data in ([42], [{"dateStr": "oops"}], {}, api_error(10, "invalid")):
            app, _ = make_app(self, {("GET", LOAD): data})
            with self.subTest(data=data), self.assertRaises(SpeedianceError):
                health.get_training_load_trend(app)


class TestStrengthAssessment(unittest.TestCase):
    def test_compare_matching_assessed_movement_only(self):
        routes = fx.standard_routes()
        routes["GET", SCORE] = {
            "totalScore": 82, "scoreUpdateTime": "2026-08-29", "weakSide": "upper",
            "upperLowerImbalance": False,
            "back": {"score": 85, "actionName": "  barbell bent over row ", "oneRepMax": 62.5},
            "chest": {"score": 70, "actionName": "Fly", "oneRepMax": 40},
            "legs": {}, "shoulder": None, "unexpected": {"score": 99},
        }
        app, _ = make_app(self, routes)
        result = health.get_strength_assessment(app, compare_recent=True)
        self.assertEqual(result["totalScore"], 82)
        self.assertFalse(result["upperLowerImbalance"])
        self.assertEqual(result["displayUnit"], "lb")
        self.assertEqual(set(result["regions"]), {"back", "chest"})
        back = result["regions"]["back"]
        self.assertEqual(back["oneRepMax"], 62.5)
        self.assertEqual(back["estimated1RM"], 63.3)
        self.assertIsNone(result["regions"]["chest"]["estimated1RM"])
        self.assertGreater(result["sessionsScanned"], 0)

    def test_only_positive_finite_capacity_counts_toward_scan_limit(self):
        rows = [
            {"trainingId": 100 + i, "type": 5, "startTime": f"2026-08-31 13:{i:02}:00",
             "totalCapacity": value}
            for i, value in enumerate((None, "invalid", True, False, -5, "-5", 0, "0", "NaN", "inf", "-inf",
                                       [], {}, 10**400))
        ]
        rows.append({"trainingId": 150, "type": 5, "startTime": "2026-08-31 14:00:00"})
        rows.extend({"trainingId": i, "type": 5, "startTime": f"2026-08-30 13:{i:02}:00",
                     "totalCapacity": "120" if i == 1 else 120} for i in range(11))
        details = [fx.DETAIL + f"cttTrainingInfoDetail/{i}" for i in range(10, 0, -1)]
        routes = {("GET", path): [{"finishedReps": []}] for path in details}
        routes["GET", details[-1]] = [fx.CTT_5001[0]]
        routes["GET", fx.HISTORY_PATH] = fx.history_route(rows)
        routes["GET", SCORE] = {"back": {"actionName": "Barbell Bent Over Row"}}
        app, fake = make_app(self, routes)

        result = health.get_strength_assessment(app, compare_recent=True)

        self.assertEqual(result["sessionsScanned"], 10)
        self.assertEqual(result["regions"]["back"]["estimated1RM"], 63.3)
        self.assertEqual([r.url.path for r in fake.requests], [SCORE, fx.HISTORY_PATH, *details])

    def test_mixed_group_id_types_share_the_best_set_across_formats(self):
        list_row = {**fx.HISTORY[1], "totalCapacity": "120"}
        free_row = fx.HISTORY[2]
        for free_id, estimate, movement_ids in (("321", 80.0, [321]), ("322", None, [322, 321])):
            with self.subTest(free_id=free_id):
                free_session = fx.free_lift(1200.0, 600.0, 60)
                free_session["actionList"][0].update(actionLibraryName="Barbell Bent Over Row", groupId=free_id)
                app, _ = make_app(self, {
                    ("GET", SCORE): {"back": {"actionName": "Barbell Bent Over Row"}},
                    ("GET", fx.HISTORY_PATH): fx.history_route([list_row, free_row]),
                    ("GET", fx.DETAIL + "cttTrainingInfoDetail/5001"): [fx.CTT_5001[0]],
                    ("GET", fx.DETAIL + "freeTraining/6001"): free_session,
                })

                result = health.get_strength_assessment(app, compare_recent=True)
                profile = coaching.get_strength_profile(app)

                self.assertEqual(result["sessionsScanned"], 2)
                self.assertEqual(result["regions"]["back"]["estimated1RM"], estimate)
                self.assertEqual(profile["sessionsScanned"], 2)
                movements = profile["movements"]
                self.assertEqual([m["groupId"] for m in movements], movement_ids)
                self.assertEqual(movements[0]["estimated1RM"], 80.0)
                self.assertEqual(movements[0]["bestSet"], {"date": "2026-07-20", "weight": 60.0, "reps": 10})
                self.assertEqual(movements[0]["sessions"], 2 if free_id == "321" else 1)

    def test_comparison_includes_exactly_the_last_90_calendar_days(self):
        rows = [
            {**fx.HISTORY[1], "trainingId": 90, "startTime": "2026-06-02 23:59:59"},
            {**fx.HISTORY[1], "trainingId": 89, "startTime": "2026-06-03 00:00:00"},
            {**fx.HISTORY[1], "trainingId": 1, "startTime": "2026-08-31 23:59:59"},
        ]
        # A server ignoring the requested dates must not fill the scan limit with future rows.
        future_ids = range(100, 110)
        future = [{**rows[-1], "trainingId": i, "startTime": "2026-09-01 00:00:00"} for i in future_ids]
        detail = fx.DETAIL + "cttTrainingInfoDetail/"
        routes = {("GET", SCORE): {"back": {"actionName": "Barbell Bent Over Row"}}}
        weights = {1: 50, 89: 75, 90: 150, **dict.fromkeys(future_ids, 200)}
        for tid, weight in weights.items():
            routes["GET", f"{detail}{tid}"] = [
                {**fx.CTT_5001[0], "finishedReps": [
                    {"finishedCount": 10, "trainingInfoDetail": {"weights": [weight] * 10}},
                ]},
            ]

        for overbroad in (False, True):
            with self.subTest(overbroad=overbroad):
                routes["GET", fx.HISTORY_PATH] = [*rows, *future] if overbroad else fx.history_route(rows)
                app, fake = make_app(self, routes)
                result = health.get_strength_assessment(app, compare_recent=True)
                self.assertEqual(result["sessionsScanned"], 2)
                self.assertEqual(result["regions"]["back"]["estimated1RM"], 100.0)
                self.assertEqual([r.url.path for r in fake.requests],
                                 [SCORE, fx.HISTORY_PATH, detail + "1", detail + "89"])
                self.assertEqual(dict(fake.requests[1].url.params),
                                 {"startDate": "2026-06-03", "endDate": "2026-08-31"})

    def test_ambiguous_names_have_no_estimate(self):
        routes = fx.standard_routes()
        routes["GET", SCORE] = {"back": {"score": 70, "actionName": "Row"}}
        routes["GET", fx.DETAIL + "cttTrainingInfoDetail/5001"] = [
            {**ex, "actionLibraryName": "Row"} for ex in fx.CTT_5001
        ]
        app, _ = make_app(self, routes)
        result = health.get_strength_assessment(app, compare_recent=True)
        self.assertIsNone(result["regions"]["back"]["estimated1RM"])

    def test_summary_only_and_empty_assessment_skip_history(self):
        for response, compare in ((None, True), ({"legs": {}, "shoulder": None}, True),
                                  ({"back": {"score": 80, "actionName": "Row"}}, False)):
            app, fake = make_app(self, {("GET", SCORE): response})
            result = health.get_strength_assessment(app, compare_recent=compare)
            self.assertEqual(result["sessionsScanned"], 0)
            self.assertIsNone(result["totalScore"])
            self.assertEqual(len(fake.requests), 1)

    def test_expired_reports_never_trigger_password_login(self):
        for path, fn in ((SCORE, health.get_strength_assessment), (LOAD, health.get_training_load_trend)):
            app, fake = make_app(self, {("GET", path): api_error(91, "expired")},
                                 creds=replace(CREDS, password="synthetic"))
            with self.assertRaises(AuthExpired):
                fn(app)
            self.assertEqual([r.method for r in fake.requests], ["GET"])


class TestCoachingWindow(unittest.TestCase):
    def test_one_day_includes_only_todays_sessions_and_health_imports(self):
        today, yesterday = "2026-08-31", "2026-08-30"
        routes = fx.standard_routes()
        routes["GET", fx.HISTORY_PATH] = [
            {**fx.HISTORY[0], "startTime": f"{yesterday} 10:00:00"},
            {**fx.HISTORY[1], "startTime": f"{today} 10:00:00"},
            {**fx.HISTORY[6], "startTime": f"{yesterday} 11:00:00"},
            {**fx.HISTORY[6], "startTime": f"{today} 11:00:00"},
        ]
        detail = fx.DETAIL + "cttTrainingInfoDetail/"
        for report in (coaching.get_strength_profile, coaching.get_athlete_snapshot, coaching.get_muscle_balance):
            with self.subTest(report=report.__name__):
                app, fake = make_app(self, routes)
                result = report(app, days=1)
                details = [r.url.path for r in fake.requests if r.url.path.startswith(detail)]
                if report is coaching.get_strength_profile:
                    self.assertEqual(result["sessionsScanned"], 1)
                    self.assertEqual(result["movements"][0]["bestSet"]["date"], today)
                    self.assertEqual(details, [detail + "5001"])
                elif report is coaching.get_athlete_snapshot:
                    self.assertEqual([r["trainingId"] for r in result["history"]], [5001])
                    self.assertEqual([r["date"] for r in result["otherActivities"]], [today])
                    self.assertEqual(details, [])
                else:
                    self.assertEqual(result["sessions"], 1)
                    self.assertTrue(result["byMuscle"])
                    self.assertEqual(details, [detail + "5001"])
                (request,) = fake.calls("GET", fx.HISTORY_PATH)
                self.assertEqual(dict(request.url.params), {"startDate": today, "endDate": today})
