"""Synthetic course completions. No network or account required."""

import asyncio
import datetime as dt
import json
import unittest

import httpx2

from speediance_mcp.server import build_server
from speediance_mcp.speediance.client import AuthExpired, Rejected, SpeedianceError
from speediance_mcp.tools.performance import get_rep_analysis, get_velocity_loss
from speediance_mcp.tools.sessions import get_calendar, get_session_detail
from tests import fixtures as fx
from tests.diagnose_course import ReadOnly, diagnose
from tests.helpers import CREDS, FakeSpeediance, api_error, make_app
from tests.test_telemetry import lifted, movement

DAY = dt.date(2026, 8, 29)
TID = 9007199254740993
CAL = "/api/app/v5/trainingCalendar/monthNew"
DETAIL = fx.DETAIL + f"courseTrainingInfoDetail/{TID}"
SUMMARY = fx.DETAIL + f"courseTrainingInfo/{TID}"
TOOLS = (get_session_detail, get_rep_analysis, get_velocity_loss)


def fixture(payload, *, kind=6, mode=2):
    record = dict(fx.HISTORY[1], trainingId=str(TID), type=kind, courseMode=mode, courseId=123)
    entry = dict(record, trainingId=TID, type=2, isFinish=1)
    return {("GET", fx.HISTORY_PATH): [record],
            ("GET", CAL): [{"date": DAY.isoformat(), "trainingPlanList": [entry]}],
            ("GET", DETAIL): payload, ("GET", SUMMARY): api_error(20, "Data not found")}


def actual():
    return [movement(dict(lifted(leftRopeSpeeds=[1, .9, .7]), targetCount=8),
                     {"finishedCount": 0, "targetCount": 10})]


class TestCourseReport(unittest.TestCase):
    def test_completed_course_and_regressions(self):
        for kind, mode in ((6, 2), (2, 1), (5, 0)):
            with self.subTest(kind=kind):
                routes = fixture(actual(), kind=kind, mode=mode)
                path = DETAIL
                if kind == 5:
                    path = fx.DETAIL + f"cttTrainingInfoDetail/{TID}"
                    routes["GET", path] = routes.pop(("GET", DETAIL))
                app, fake = make_app(self, routes)
                entry, = get_calendar(app, "2026-08")["days"][0]["trainingPlanList"]
                self.assertEqual(entry["openWith"], {"tool": "get_session_detail", "training_id": TID})
                result = get_session_detail(app, TID, type=1)
                row, = result["exercises"]
                self.assertEqual((row["reps"], row["weights"]), ([3], [30]))
                entry, = row["setLog"]
                self.assertEqual((entry["reps"], entry["targetReps"], entry["weight"]), (3, 8, 30))
                trace = get_rep_analysis(app, TID)["exercises"][0]["sets"][0]
                self.assertEqual([r["speedMps"] for r in trace["left"]], [1, .9, .7])
                self.assertEqual(get_velocity_loss(app, TID)["exercises"][0]["sets"][0]["left"]["lossPct"], 30)
                self.assertEqual(len(fake.calls("GET", path)), 3)
                if kind == 6:
                    self.assertTrue(all(r.method == "GET" and r.url.path in (fx.HISTORY_PATH, CAL, DETAIL)
                                        for r in fake.requests))

    def test_empty_or_targets_only(self):
        for payload in ([], [movement({"targetCount": 8, "weight": 20})]):
            app, _ = make_app(self, fixture(payload))
            for tool in TOOLS:
                result = tool(app, TID)
                self.assertEqual(result["detailStatus"], "details_unavailable")
                self.assertEqual(result["exercises"], [])

    def test_missing_status_survives_mcp_serialization(self):
        app, _ = make_app(self, fixture([]))
        server = build_server(app)
        for tool in TOOLS:
            reply = asyncio.run(server.call_tool(tool.__name__, {"training_id": TID}))
            body = json.loads(reply.content[0].text)
            self.assertEqual(body["detailStatus"], "details_unavailable")
            self.assertEqual(body["trainingId"], TID)
            if tool != get_session_detail:
                self.assertEqual(reply.structured_content, body)

    def test_actuals_without_traces(self):
        app, _ = make_app(self, fixture([movement(lifted())]))
        self.assertEqual(get_session_detail(app, TID)["exercises"][0]["setLog"][0]["reps"], 3)
        self.assertEqual(get_rep_analysis(app, TID)["detailStatus"], "no_matching_telemetry")
        self.assertEqual(get_velocity_loss(app, TID)["detailStatus"], "no_matching_speeds")

    def test_collision_and_binding_fail_before_detail(self):
        for change in ("duplicate", "date", "mode", "type", "course", "finish", "history", "missing"):
            with self.subTest(change=change):
                routes = fixture(actual())
                day = routes["GET", CAL][0]
                plans = day["trainingPlanList"]
                if change == "duplicate":
                    plans.append(dict(plans[0]))
                elif change == "date":
                    day["date"] = "2026-08-28"
                elif change == "history":
                    routes["GET", fx.HISTORY_PATH].append(dict(plans[0], type=5))
                elif change == "missing":
                    plans.clear()
                else:
                    plans[0].update({"mode": {"courseMode": 1}, "type": {"type": 3},
                                     "course": {"courseId": 99}, "finish": {"isFinish": 0}}[change])
                app, fake = make_app(self, routes)
                for tool in TOOLS:
                    with self.assertRaises(SpeedianceError):
                        tool(app, TID)
                self.assertFalse(any(fx.DETAIL in r.url.path for r in fake.requests))

    def test_errors_are_not_empty_results(self):
        for payload in (api_error(20, "Data not found"), api_error(42, "Rejected"),
                        httpx2.Response(500), {"actionList": []}, [dict(actual()[0], trainingId=TID-1)],
                        [movement(dict(lifted(), courseId=99))], [{"finishedReps": "invalid"}]):
            app, fake = make_app(self, fixture(payload))
            for tool in TOOLS:
                with self.assertRaises(SpeedianceError):
                    tool(app, TID)
                self.assertEqual(fake.requests[-1].url.path, DETAIL)

    def test_other_history_six_preserves_free_lift(self):
        routes = fixture([], mode=1)
        routes["GET", fx.DETAIL + f"freeTraining/{TID}"] = api_error(20, "Data not found")
        app, fake = make_app(self, routes)
        with self.assertRaises(Rejected):
            get_session_detail(app, TID, type=2)
        self.assertFalse(fake.calls("GET", CAL))


class TestDiagnostic(unittest.TestCase):
    def test_redacted_day_request_and_headers(self):
        for go in (False, True):
            routes = fixture(actual())
            routes["GET", fx.HISTORY_PATH][0]["private-key"] = "private-value"
            fake = FakeSpeediance(routes)
            client = ReadOnly(CREDS, go=go, transport=fake.transport(), min_interval=0)
            self.addCleanup(client.close)
            report = diagnose(client, DAY, TID)
            self.assertTrue(all(report["observed"].values()))
            self.assertEqual(report["courseTrainingInfo"], {"code": 20})
            for value in (str(TID), CREDS.token, CREDS.email, "private-key", "private-value", DAY.isoformat()):
                self.assertNotIn(value, json.dumps(report))
            self.assertEqual([r.url.path for r in fake.requests], [fx.HISTORY_PATH, CAL, SUMMARY, DETAIL])
            self.assertEqual(dict(fake.requests[0].url.params), {"startDate": "2026-08-29", "endDate": "2026-08-30"})
            self.assertTrue(all(r.method == "GET" and r.headers["Versioncode"] == ("40400" if go else "41000")
                                for r in fake.requests))
            self.assertFalse(fake.requests[-1].url.query)

    def test_empty_course_detail_after_summary_rejection(self):
        fake = FakeSpeediance(fixture([]))
        client = ReadOnly(CREDS, transport=fake.transport(), min_interval=0)
        self.addCleanup(client.close)
        report = diagnose(client, DAY, TID)
        self.assertEqual(report["courseTrainingInfoDetail"], {"shape": []})
        self.assertFalse(any(report["observed"].values()))

    def test_auth_stops_without_login(self):
        fake = FakeSpeediance({("GET", fx.HISTORY_PATH): api_error(91, "expired")})
        client = ReadOnly(CREDS, transport=fake.transport(), min_interval=0)
        self.addCleanup(client.close)
        with self.assertRaises(AuthExpired):
            diagnose(client, DAY, TID)
        self.assertEqual([r.method for r in fake.requests], ["GET"])
