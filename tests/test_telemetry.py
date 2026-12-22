"""Cable traces are independent and may be incomplete. All telemetry here is synthetic."""

import json
import unittest

from mcp.server.mcpserver.exceptions import ToolError

from speediance_mcp.speediance.api import SessionNotFound
from speediance_mcp.tools import performance
from tests import fixtures as fx
from tests.helpers import make_app


def movement(*sets, **extra):
    return {"actionLibraryName": "Press", "actionLibraryGroupId": 15, "completionMethod": 1,
            "finishedReps": list(sets), **extra}


def lifted(**channels):
    return {"finishedCount": 3, "trainingInfoDetail": {"leftWeights": [15], "rightWeights": [15], **channels}}


def session(test, *exercises):
    return make_app(test, {("GET", fx.HISTORY_PATH): [fx.HISTORY[1]],
                           ("GET", fx.DETAIL + "cttTrainingInfoDetail/5001"): list(exercises)})


class TestCableReportGroupIds(unittest.TestCase):
    def test_exact_group_ids_in_both_session_formats(self):
        group_id = 9007199254740993
        invalid_ids = (None, True, 0, -7, 15.0, "15.0", "15.5", "1e0", "invalid")
        for raw_id in (str(group_id), group_id):
            ids = (raw_id, *invalid_ids)
            detail = lifted(leftWatts=[100], rightWatts=[80], leftRopeSpeeds=[1], rightRopeSpeeds=[1])
            list_payload = [movement(detail, actionLibraryGroupId=gid) for gid in ids]
            free_payload = fx.free_lift(900, 990, 45)
            action = free_payload["actionList"][0]
            action["setList"][0]["rawRepList"] = [
                {"side": "left", "speedMps": 1, "powerWatt": 100, "weight": 15},
                {"side": "right", "speedMps": 1, "powerWatt": 80, "weight": 15},
            ]
            free_payload["actionList"] = [{**action, "groupId": gid} for gid in ids]
            for record, route, payload in ((fx.HISTORY[1], "cttTrainingInfoDetail", list_payload),
                                           (fx.HISTORY[2], "freeTraining", free_payload)):
                tid = record["trainingId"]
                app, _ = make_app(self, {("GET", fx.HISTORY_PATH): [record],
                                         ("GET", fx.DETAIL + f"{route}/{tid}"): payload})
                reports = (
                    (performance.get_rep_analysis, {"training_id": tid}, "exercises"),
                    (performance.get_velocity_loss, {"training_id": tid}, "exercises"),
                    (performance.get_strength_balance, {"days": 90}, "comparisons"),
                )
                for report, kwargs, key in reports:
                    with self.subTest(raw_id=raw_id, route=route, report=report.__name__):
                        get_ids = [row["groupId"] for row in report(app, group_id=group_id, **kwargs)[key]]
                        self.assertEqual(get_ids, [group_id])
                        for other in (9007199254740992, 1, 15, -7):
                            self.assertEqual(report(app, group_id=other, **kwargs)[key], [])
                        self.assertEqual([row["groupId"] for row in report(app, group_id=0, **kwargs)[key]],
                                         [group_id, *([None] * len(invalid_ids))])


class TestRepAnalysis(unittest.TestCase):
    def test_ragged_columns_preserve_indices_without_cross_cable_pairing(self):
        detail = lifted(leftWatts=[120, None, 90], leftRopeSpeeds="1,0.8,0.7", leftAmplitudes=[0.6, 0.55],
                        rightWatts=[90, 85], rightRopeSpeeds=[0.9], uuid="private")
        app, fake = session(self, movement({"finishedCount": 0}, detail, forceControlScore=75,
                                          amplitudeStableScore=80, leftOneRepMax=20, rightOneRepMax=22),
                            movement(detail, actionLibraryGroupId=21))
        report = performance.get_rep_analysis(app, 5001, group_id=15)
        self.assertNotIn("private", json.dumps(report))
        (exercise,) = report["exercises"]
        self.assertEqual(exercise["groupId"], 15)
        self.assertEqual(exercise["amplitudeStableScore"], 80)
        self.assertEqual(exercise["leftOneRepMax"], 20)
        (trace,) = exercise["sets"]
        self.assertEqual(trace["setIndex"], 1)
        self.assertEqual([r["watts"] for r in trace["left"]], [120, None, 90])
        self.assertEqual([r["speedMps"] for r in trace["left"]], [1, 0.8, 0.7])
        self.assertEqual([r["amplitudeM"] for r in trace["left"]], [0.6, 0.55, None])
        self.assertEqual([r["speedMps"] for r in trace["right"]], [0.9, None])
        self.assertEqual(len(fake.requests), 2)

    def test_invalid_samples_and_non_repetition_sets(self):
        bad = lifted(leftWatts=[True, "Infinity", -1], leftRopeSpeeds=[0, "nan", 0.8], leftAmplitudes={})
        app, _ = session(self, movement(bad), movement(bad, completionMethod=0), movement(bad, completionMethod=5),
                         movement({"finishedCount": 1, "trainingInfoDetail": "bad"}), movement(lifted()))
        (exercise,) = performance.get_rep_analysis(app, 5001)["exercises"]
        reps = exercise["sets"][0]["left"]
        self.assertEqual([r["watts"] for r in reps], [None] * 3)
        self.assertEqual([r["speedMps"] for r in reps], [None, None, 0.8])

    def test_free_lift_interleaved_cables_and_unscaled_measurements(self):
        free = fx.free_lift(900, 990, 45)
        free["actionList"][0]["setList"][0]["rawRepList"] = [
            {"side": "left", "repIndex": 3, "speedMps": 0.5, "weight": 99},
            {"side": "right", "repIndex": 2, "speedMps": 0.7, "weight": 99},
            {"side": "left", "repIndex": 1, "speedMps": 1, "powerWatt": 110, "amplitude": 0.55, "weight": 99},
            {"side": "unknown", "repIndex": 4, "powerWatt": 1000},
        ]
        routes = fx.standard_routes()
        routes["GET", fx.DETAIL + "freeTraining/6001"] = free
        app, _ = make_app(self, routes)
        (exercise,) = performance.get_rep_analysis(app, 6001)["exercises"]
        self.assertEqual(exercise["groupId"], 424)
        (trace,) = exercise["sets"]
        self.assertEqual(trace["left"][0], {"speedMps": 1, "watts": 110, "amplitudeM": 0.55})
        self.assertEqual(trace["left"][1]["speedMps"], 0.5)
        self.assertEqual(len(trace["right"]), 1)

    def test_quick_lift_uses_detail_fallback(self):
        routes = fx.standard_routes()
        routes["GET", fx.DETAIL + "freeTrainingDetail/6002"] = [movement(lifted(leftWatts=[120]))]
        app, _ = make_app(self, routes)
        self.assertTrue(performance.get_rep_analysis(app, 6002)["exercises"])

    def test_missing_telemetry_and_unknown_session(self):
        app, fake = make_app(self)
        self.assertEqual(performance.get_rep_analysis(app, 5001)["exercises"], [])
        self.assertEqual(performance.get_velocity_loss(app, 5001)["exercises"], [])
        with self.assertRaises(SessionNotFound):
            performance.get_rep_analysis(app, 999)
        self.assertFalse(any(r.url.path.endswith("/999") for r in fake.requests))

    def test_manual_and_imported_rows_never_get_detail_requests(self):
        for extra in ({"type": 10}, {"belongUserHealth": 1}):
            app, fake = make_app(self, {("GET", fx.HISTORY_PATH): [{**fx.HISTORY[1], **extra}]})
            self.assertEqual(performance.get_rep_analysis(app, 5001)["exercises"], [])
            self.assertEqual(len(fake.requests), 1)


class TestVelocityLoss(unittest.TestCase):
    def test_peak_to_final_and_between_set_peaks_are_separate_per_cable(self):
        app, _ = session(self, movement(lifted(leftRopeSpeeds=[0.8, 1, 0.6], rightRopeSpeeds=[1.2, 1.1, 0.9]),
                                        lifted(leftRopeSpeeds=[0.8, 0.6, 0.4], rightRopeSpeeds=[1.1, 1.2, 1.5])))
        (exercise,) = performance.get_velocity_loss(app, 5001)["exercises"]
        first, second = exercise["sets"]
        self.assertEqual(first["left"]["lossPct"], 40)
        self.assertEqual(first["right"]["lossPct"], 25)
        self.assertIsNone(first["left"]["vsFirstSetPct"])
        self.assertEqual(second["left"]["lossPct"], 50)
        self.assertEqual(second["left"]["vsFirstSetPct"], 20)
        self.assertEqual(second["right"]["vsFirstSetPct"], -25)
        self.assertEqual(second["right"]["lossPct"], 0)

    def test_short_trace_does_not_substitute_the_penultimate_rep_for_the_last(self):
        app, _ = session(self, movement({**lifted(leftRopeSpeeds=[1.0, 0.8]), "leftCount": 3}))
        (exercise,) = performance.get_velocity_loss(app, 5001)["exercises"]
        (trace,) = exercise["sets"]
        self.assertIsNone(trace["left"]["lastSpeedMps"])
        self.assertIsNone(trace["left"]["lossPct"])

    def test_free_lift_uses_per_cable_count(self):
        free = fx.free_lift(900, 990, 45)
        raw = free["actionList"][0]["setList"][0]
        raw["summary"].update(leftReps=3, rightReps=2)
        raw["rawRepList"] = [{"side": side, "speedMps": speed} for speed in (1, 0.7) for side in ("left", "right")]
        routes = fx.standard_routes()
        routes["GET", fx.DETAIL + "freeTraining/6001"] = free
        app, _ = make_app(self, routes)
        (exercise,) = performance.get_velocity_loss(app, 6001)["exercises"]
        (trace,) = exercise["sets"]
        self.assertIsNone(trace["left"]["lossPct"])
        self.assertEqual(trace["right"]["lossPct"], 30)

    def test_missing_last_speed_and_single_sample_do_not_imply_zero_loss(self):
        app, _ = session(self, movement(lifted(leftRopeSpeeds=[1, 0.8, None], rightRopeSpeeds=[0.6]),
                                        lifted(leftWatts=[40, 30, 25], leftRopeSpeeds=[1, 0.8])))
        (exercise,) = performance.get_velocity_loss(app, 5001)["exercises"]
        first, second = exercise["sets"]
        self.assertIsNone(first["left"]["lossPct"])
        self.assertIsNone(first["right"]["lossPct"])
        self.assertIsNone(second["left"]["lossPct"])
        self.assertIsNone(second["right"])


class TestStrengthBalance(unittest.TestCase):
    def test_same_set_power_only_and_chronological_sessions(self):
        both = lifted(leftWatts=[90, 110], rightWatts=[80, 90, 70])
        exclude = [{**both, "leftRight": 1}, lifted(leftWatts=[500]),
                   lifted(leftWatts=[500], rightWatts=[20], rightWeights=[10])]
        routes = {("GET", fx.HISTORY_PATH): [*fx.HISTORY[:2], {**fx.HISTORY[1], "belongUserHealth": 1}],
                  ("GET", fx.DETAIL + "cttTrainingInfoDetail/5000"): [movement(both, *exclude)],
                  ("GET", fx.DETAIL + "cttTrainingInfoDetail/5001"): [
                      movement(both, lifted(leftWatts=[60], rightWatts=[80]), actionLibraryGroupId=15),
                      movement(both, actionLibraryGroupId=16)]}
        app, fake = make_app(self, routes)
        report = performance.get_strength_balance(app, group_id=15, days=14)
        self.assertEqual(report["sessionsScanned"], 2)
        self.assertEqual(len(fake.requests), 3)
        before, after = report["comparisons"]
        self.assertEqual(before["trainingId"], 5000)
        self.assertEqual(before["sets"], 1)
        self.assertEqual((before["leftWatts"], before["rightWatts"]), (100, 80))
        self.assertEqual(before["gapPct"], 20)
        self.assertEqual(after["sets"], 2)
        self.assertEqual((after["leftWatts"], after["rightWatts"]), (80, 80))
        self.assertEqual(after["gapPct"], 0)

    def test_requests_are_bounded_and_invalid_windows_rejected(self):
        rows = [{**fx.HISTORY[1], "trainingId": i} for i in range(1, 16)]
        routes = {("GET", fx.HISTORY_PATH): rows}
        routes.update({("GET", fx.DETAIL + f"cttTrainingInfoDetail/{i}"): [] for i in range(1, 16)})
        app, fake = make_app(self, routes)
        for days in (0, 91, True, 2.5):
            with self.assertRaises(ToolError):
                performance.get_strength_balance(app, days=days)
        self.assertFalse(fake.requests)
        result = performance.get_strength_balance(app)
        self.assertEqual(result["sessionsScanned"], 10)
        self.assertEqual(result["comparisons"], [])
        self.assertEqual(len(fake.requests), 11)
