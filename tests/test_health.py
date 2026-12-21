"""Synthetic offline tests for the opt-in health tools (adapted from upstream PR #1)."""

import asyncio
import json
import unittest
from dataclasses import replace

from speediance_mcp.server import INSTRUCTIONS, build_server
from speediance_mcp.speediance.client import AuthExpired
from speediance_mcp.tools import coaching
from tests import fixtures as fx
from tests.helpers import CREDS, api_error, make_app

HEALTH = "/api/mobile/userHealth/"
CONDITION = HEALTH + "physicalCondition/detailByDate"
SLEEP = HEALTH + "sleep"
BODY = HEALTH + "newIndex/healthData"
SCORES = HEALTH + "newIndex/healthScore"
RECOVERY_FEEDS = {
    CONDITION: {"physicalConditionResp": {"dateStr": "2026-08-31", "physicalConditionScore": 60,
                                           "fitness": 90, "fatigue": 72, "trainingStatus": 0.8}},
    SLEEP: {"sleep": 28800, "sleepScore": 83, "dtos": [{"sleepType": 5, "sleep": 4000}]},
    HEALTH + "sleepStandard": {"deepList": [0.09, 0.21]},
    HEALTH + "monitor/detail": {"stress": {"value": 31, "extData": {
        "lowerBound": 40, "upperBound": 80, "hasBasicData": True}}},
    HEALTH + "monitor/index": {"stress": {"trendList": [{"date": "2026-08-30", "val": 45}]}},
    "/api/app/userDataStat/trainingMuscleDetail": [{"trainingPartId2": 11, "muscleDetailList": [
        {"fatigue": 3, "muscleGroupName": "Pecs", "isTrained": True}]}],
    "/api/app/userDataStat/trainingPartFatigueInfo": [],
    "/api/mobile/homePageInfo/topIndicatorVal": {"trainingLoadResp": {
        "trainingLoadUnit": "TRIMP", "recommendMin": 10, "recommendMax": 100}},
}


def routes_for(feeds):
    return {("GET", path): data for path, data in feeds.items()}


def call(app, name, **args):
    result = asyncio.run(build_server(app).call_tool(name, args))
    if result.is_error:
        raise AssertionError(result.content[0].text)
    return json.loads(result.content[0].text)


class TestHealth(unittest.TestCase):
    def test_recovery_is_explicit_and_registered_in_both_modes(self):
        for mode in ("local", "remote"):
            with self.subTest(mode=mode):
                app, fake = make_app(self, routes_for(RECOVERY_FEEDS), mode=mode)
                got = call(app, "get_recovery", date="2026-08-31")
                self.assertEqual(got["date"], "2026-08-31")
                self.assertEqual(got["trainingStatus"]["conditionScore"], 60)
                self.assertEqual(got["sleep"]["asleepMinutes"], 480)
                self.assertTrue(got["sleep"]["stages"]["deep"]["inRange"])
                self.assertEqual(got["wellnessMonitor"][0]["fullDay"]["status"], "below")
                self.assertEqual(got["wellnessMonitor"][0]["overnight"]["latest"], 45)
                self.assertEqual(got["fatiguedMuscles"], ["Pecs"])
                self.assertEqual(got["trainingLoadTarget"]["recommendMax"], 100)
                self.assertEqual(got["feeds"]["partFatigue"], "empty")
                self.assertEqual({(r.method, r.url.path) for r in fake.requests}, set(routes_for(RECOVERY_FEEDS)))
                self.assertEqual(fake.calls("GET", CONDITION)[0].url.params["dateStr"], "2026-08-31")

    def test_snapshot_does_not_read_health_even_when_available(self):
        app, fake = make_app(self, {**fx.standard_routes(), **routes_for(RECOVERY_FEEDS)})
        self.assertNotIn("recovery", coaching.get_athlete_snapshot(app))
        self.assertFalse(any(r.url.path in RECOVERY_FEEDS for r in fake.requests))
        self.assertTrue(all(name not in INSTRUCTIONS for name in ("get_recovery", "get_readiness_trend", "get_body_metrics")))

    def test_recovery_distinguishes_unavailable_and_empty_feeds(self):
        routes = routes_for(RECOVERY_FEEDS)
        del routes[("GET", SLEEP)]
        routes[("GET", HEALTH + "sleepStandard")] = None
        app, _ = make_app(self, routes)
        got = call(app, "get_recovery")
        self.assertEqual(got["feeds"]["sleep"], "error")
        self.assertEqual(got["feeds"]["sleepStandard"], "empty")
        self.assertIsNone(got["sleep"])
        self.assertIn("unknown", got["dataWarning"])

    def test_recovery_reports_malformed_feeds_without_inventing_normal_metrics(self):
        app, _ = make_app(self, routes_for({**RECOVERY_FEEDS, CONDITION: ["not a readiness object"],
            SLEEP: {"sleep": "invalid"}, HEALTH + "monitor/detail": {
                "stress": {"value": "invalid", "extData": {"hasBasicData": True, "lowerBound": 40, "upperBound": 80}}
            }}))
        got = call(app, "get_recovery")
        self.assertEqual(got["feeds"]["trainingStatus"], "error")
        self.assertIsNone(got["trainingStatus"])
        self.assertIsNone(got["sleep"])
        self.assertEqual(got["outOfBaseline"], [])
        self.assertNotIn("fullDay", got["wellnessMonitor"][0])

    def test_readiness_trend_fetches_only_the_requested_days(self):
        app, fake = make_app(self, routes_for(RECOVERY_FEEDS))
        got = call(app, "get_readiness_trend", days=2)
        self.assertEqual([r["date"] for r in got["trend"]], ["2026-08-30", "2026-08-31"])
        self.assertEqual([r["deepMinutes"] for r in got["trend"]], [67, 67])
        self.assertEqual([r.url.params["dateStr"] for r in fake.calls("GET", SLEEP)], ["2026-08-30", "2026-08-31"])
        self.assertEqual(len(fake.requests), 4)

    def test_body_metrics_omit_absent_values(self):
        app, fake = make_app(self, routes_for({BODY: {"weight": {"value": 70}, "bmi": {}},
                                               SCORES: {"crfScore": {"value": 60}}}))
        got = call(app, "get_body_metrics")
        self.assertEqual(got["body"], {"weight": {"value": 70, "at": None}})
        self.assertEqual(got["scores"], {"cardioFitness": 60})
        self.assertEqual(got["displayUnit"], "lb")
        self.assertEqual(len(fake.requests), 2)

    def test_expired_health_read_does_not_trigger_password_relogin(self):
        app, fake = make_app(self, routes_for({CONDITION: api_error(91, "Login expired")}),
                             creds=replace(CREDS, password="synthetic-test"))
        # Exercise the health reader through the API method once it is in place.
        with self.assertRaises(AuthExpired):
            app.api.physical_condition("2026-08-31")
        self.assertEqual([(r.method, r.url.path) for r in fake.requests], [("GET", CONDITION)])
