from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import unittest

from mcp.server.mcpserver.exceptions import ToolError

from speediance_mcp.server import build_server
from tests import fixtures as fx
from tests.helpers import CREDS, make_app
from tests.test_tools_workouts import KG_CREDS, TemplateStore

CODE = fx.TEMPLATES[0]["code"]
CHANGE = {"exercise": 1, "actionLibraryId": 3210, "weights": [9.5, None]}


class TestWorkoutWeights(unittest.TestCase):
    def setUp(self):
        self.store = TemplateStore(kg_server=True)
        self.detail = self.store.details[CODE]
        self.action = self.detail["actionLibraryList"][0]
        self.app, self.fake = make_app(self, self.store.routes(), creds=KG_CREDS)
        self.server = build_server(self.app, allowed_tools=["update_workout_weights"])

    def call(self, changes=None, **options):
        args = {"template_id": CODE, "changes": [CHANGE] if changes is None else changes, "unit": "kg", **options}
        result = asyncio.run(self.server.call_tool("update_workout_weights", args))
        return json.loads(result.content[0].text)

    def apply(self, changes=None, **options):
        preview = self.call(changes, **options)
        self.assertFalse(preview["saved"])
        self.assertTrue(preview["dry_run"])
        self.assertEqual(self.store.posts, [])
        return self.call(changes, dry_run=False, preview_token=preview["preview_token"], **options)

    def test_selective_batch_preserves_preset_and_timed_movements(self):
        # App detail uses scalar completionMethod/countType alongside per-set CSV fields.
        actions = []
        for pos, (variant, sets) in enumerate([(3210, 3), (4160, 3), (6000, 4), (2940, 4), (9000, 3), (9000, 3)], 1):
            def repeat(value, count=sets):
                return ",".join([str(value)] * count)

            timed = pos > 4
            actions.append(dict(sort=pos, groupId=variant // 10, actionLibraryId=variant, templatePresetId=1,
                                completionMethod=0 if timed else 1, countType=2, selectCompletionMethod=repeat(1),
                                setsAndReps=repeat(30 if timed else 8), weights=repeat(0 if timed else 5),
                                breakTime2=repeat(30, sets - 1) + ",75", leftRight="1,2,1,2" if pos == 3 else repeat(0),
                                sportMode=repeat(1), level=repeat(0), counterweight2="", capacity=0 if timed else 40 * sets))
        self.detail.update(actionLibraryList=list(reversed(actions)), bgColor=7, totalCapacity=0, actionNum=6)
        self.store.rows[0]["actionNum"] = 6
        before = copy.deepcopy(actions)
        changes = [{"exercise": i, "actionLibraryId": actions[i-1]["actionLibraryId"],
                    "weights": [8.5] * (3 if i == 1 else 4), "switch_to_customize": True} for i in (1, 3, 4)]
        preview = self.call(changes)
        self.assertEqual([(c["exercise"], c["presetBefore"], c["presetAfter"]) for c in preview["changes"]],
                         [(1, 1, -1), (3, 1, -1), (4, 1, -1)])
        self.assertTrue(all(r.method == "GET" for r in self.fake.requests))
        result = self.apply(changes)
        self.assertTrue(result["verified"], result)
        post, = self.store.posts
        self.assertAlmostEqual(post["totalCapacity"], (11 * 8 * 8.5 + 120) * 2.2)
        self.assertEqual((post["id"], post["name"], post["bgColor"]), (9001, "Pull Day", 7))
        for i, (old, sent) in enumerate(zip(before, post["actionLibraryList"], strict=True), 1):
            old.pop("sort")
            old["breakTime"] = old["breakTime2"]
            if i in (1, 3, 4):
                count = 3 if i == 1 else 4
                old.update(weights=",".join(["18.7"] * count), capacity=round(count * 149.6, 1), templatePresetId=-1)
            self.assertEqual(sent, old)
        self.assertFalse(self.fake.calls("POST", fx.RESERVE_PATH))

    def test_partial_weight_change_keeps_opaque_fields_and_precision(self):
        self.store.kg_server = False
        self.app, self.fake = make_app(self, self.store.routes(), creds=CREDS)
        self.server = build_server(self.app)
        self.action.update(weights="30.0,39.125", sportMode="3,2", leftRight="2,1", counterweight="7,9",
                           counterweight2="0,0", breakTime="15,20", selectCompletionMethod="0,4", countType="3,3")
        result = self.apply(unit="lb")
        self.assertTrue(result["verified"])
        self.assertEqual(result["changes"][0]["after"], [9.5, 39.125])
        expected = {k: v for k, v in self.action.items() if k not in ("sort", "title")}
        expected.update(groupId=321, weights="9.5,39.125", capacity=505.25)
        self.assertEqual(self.store.posts[0]["actionLibraryList"], [expected])

    def test_duplicate_variants_are_addressed_by_position(self):
        self.detail["actionLibraryList"].append(dict(self.action, sort=2, sportMode="1,3"))
        self.store.rows[0]["actionNum"] = 2
        result = self.apply([{**CHANGE, "exercise": 2}])
        self.assertTrue(result["verified"])
        first, second = self.store.posts[0]["actionLibraryList"]
        self.assertEqual((first["weights"], second["weights"], second["sportMode"]), ("66,88", "20.9,88", "1,3"))

    def test_no_change_never_saves(self):
        result = self.apply([{**CHANGE, "weights": [30, None]}])
        self.assertEqual(result["changes"], [])
        self.assertFalse(result["saved"])
        self.assertEqual(self.store.posts, [])

    def test_invalid_changes_never_write(self):
        for change in ({"weights": [False, 20]}, {"weights": [None, None]}, {"weights": [1]}, {"weights": [10.5, 2]},
                       {"weights": [101, None]}, {"weights": [-1, 0]}, {"weights": ["5", 3]}, {"exercise": True},
                       {"exercise": 2}, {"exercise": 0}, {"actionLibraryId": 3215}, {"reps": [12, 12]},
                       {"switch_to_customize": True}, {"switch_to_customize": "false"}):
            with self.subTest(change=change), self.assertRaises(ToolError):
                self.call([{**CHANGE, **change}])
        for options in ({"changes": [CHANGE, CHANGE]}, {"changes": []}, {"unit": "lb"}, {"dry_run": False},
                        {"dry_run": "false"}, {"dry_run": False, "preview_token": "made up"}):
            with self.subTest(options=options), self.assertRaises(ToolError):
                self.call(**options)
        self.assertEqual(self.store.posts, [])

    def test_invalid_or_ineligible_stored_prescriptions(self):
        original = self.action.copy()
        convert = {**CHANGE, "weights": [15, 20], "switch_to_customize": True}
        for fields, change in (({"templatePresetId": 1}, CHANGE),
                               ({"templatePresetId": 1}, {**CHANGE, "switch_to_customize": True}),
                               ({"templatePresetId": 1, "counterweight2": "13,12"}, convert),
                               ({"templatePresetId": 5, "counterweight": "1,1"}, convert),
                               ({"templatePresetId": 8}, convert),
                               ({"actionLibraryId": 9000}, {**CHANGE, "actionLibraryId": 9000}),
                               ({"actionLibraryId": 7000, "level": "7,8"}, {**CHANGE, "actionLibraryId": 7000}),
                               ({"completionMethod": 0}, CHANGE), ({"sort": None}, CHANGE),
                               ({"setsAndReps": "8,"}, CHANGE), ({"breakTime2": ""}, CHANGE)):
            self.detail["actionLibraryList"] = [{**original, **fields}]
            with self.subTest(fields=fields), self.assertRaises(ToolError):
                self.call([change])
        self.assertEqual(self.store.posts, [])

    def test_timed_count_type_without_completion_method_never_writes(self):
        self.action.pop("completionMethod", None)
        self.action.update(countType="2,2", setsAndReps="30,45")
        with self.assertRaisesRegex(ToolError, "only repetition exercises"):
            self.apply()
        self.assertEqual(self.fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_mixed_count_type_conflicting_with_reps_never_writes(self):
        self.action.update(completionMethod=1, countType="1,2", setsAndReps="12,45")
        with self.assertRaisesRegex(ToolError, "only repetition exercises"):
            self.apply()
        self.assertEqual(self.fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_boolean_counterweights_block_preset_conversion(self):
        convert = {**CHANGE, "weights": [15, 20], "switch_to_customize": True}
        self.action["templatePresetId"] = 1
        for key in ("counterweight", "counterweight2"):
            with self.subTest(key=key):
                self.action[key] = False
                with self.assertRaisesRegex(ToolError, "Cannot preserve"):
                    self.call([convert])
            self.action.pop(key)
        self.assertEqual(self.fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_boolean_counterweights_on_untouched_exercise_block_save(self):
        self.store.rows[0]["actionNum"] = 2
        for key in ("counterweight", "counterweight2"):
            for value in (False, True):
                with self.subTest(key=key, value=value):
                    untouched = {**self.action, "sort": 2, key: value}
                    self.detail["actionLibraryList"][1:] = [untouched]
                    with self.assertRaisesRegex(ToolError, "Cannot preserve"):
                        self.call()
                    self.assertEqual(self.fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_stale_preview_and_mid_write_race(self):
        token = self.call()["preview_token"]
        with self.assertRaisesRegex(ToolError, "preview_token"):
            self.call([{**CHANGE, "weights": [15, None]}], dry_run=False, preview_token=token)
        self.action["breakTime2"] = "30,40"
        with self.assertRaisesRegex(ToolError, "preview_token"):
            self.call(dry_run=False, preview_token=token)
        token = self.call()["preview_token"]
        changed = copy.deepcopy(self.detail)
        changed["actionLibraryList"][0]["setsAndReps"] = "10,8"
        reads = iter([self.detail, changed])
        self.fake.routes["GET", fx.TEMPLATE_DETAIL_PATH] = lambda req: next(reads)
        with self.assertRaisesRegex(ToolError, "changed before saving"):
            self.call(dry_run=False, preview_token=token)
        self.assertEqual(self.store.posts, [])

    def test_last_detail_read_rejects_type_changes_in_any_exercise(self):
        self.action.update(completionMethod=1, counterweight=0, counterweight2=0, capacity=0)
        self.detail["actionLibraryList"].append(dict(self.action, sort=2))
        self.store.rows[0]["actionNum"] = 2
        token = self.call()["preview_token"]
        for index in (0, 1):
            for key, value in (("completionMethod", True), ("counterweight", False),
                               ("counterweight2", False), ("capacity", 0.0)):
                with self.subTest(exercise=index + 1, key=key):
                    fresh = copy.deepcopy(self.detail)
                    fresh["actionLibraryList"][index][key] = value
                    reads = iter([self.detail, fresh])
                    self.fake.routes["GET", fx.TEMPLATE_DETAIL_PATH] = (
                        lambda req, reads=reads: next(reads, self.store.details[CODE])
                    )
                    before = len(self.fake.calls("GET", fx.TEMPLATE_DETAIL_PATH))
                    with self.assertRaisesRegex(ToolError, "changed before saving"):
                        self.call(dry_run=False, preview_token=token)
                    self.assertEqual(len(self.fake.calls("GET", fx.TEMPLATE_DETAIL_PATH)) - before, 2)
                    self.assertEqual(self.fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_last_detail_read_accepts_media_url_change(self):
        self.action.update(completionMethod=1, counterweight=0, counterweight2=0, videoUrl="https://example.test/old")
        token = self.call()["preview_token"]
        fresh = copy.deepcopy(self.detail)
        fresh["actionLibraryList"][0]["videoUrl"] = "https://example.test/new"
        reads = iter([self.detail, fresh])
        self.fake.routes["GET", fx.TEMPLATE_DETAIL_PATH] = lambda req: next(reads, self.store.details[CODE])
        result = self.call(dry_run=False, preview_token=token)
        self.assertIs(result["verified"], True)
        self.assertIs(result["saved"], True)
        self.assertEqual(len(self.fake.calls("GET", fx.TEMPLATE_DETAIL_PATH)), 4)
        self.assertEqual(len(self.fake.calls("POST", fx.SAVE_TEMPLATE_PATH)), 1)
        sent, = self.store.posts[0]["actionLibraryList"]
        self.assertNotIn("videoUrl", sent)

    def test_preview_cannot_cross_accounts(self):
        token = self.call()["preview_token"]
        other, fake = make_app(self, self.store.routes(), creds=dataclasses.replace(KG_CREDS, user_id="2002"))
        self.server = build_server(other)
        with self.assertRaisesRegex(ToolError, "preview_token"):
            self.call(dry_run=False, preview_token=token)
        self.assertTrue(all(r.method == "GET" for r in fake.requests))

    def test_corrupt_untouched_exercise_blocks_whole_batch(self):
        self.detail["actionLibraryList"].append(dict(self.action, sort=2, breakTime2="30,"))
        self.store.rows[0]["actionNum"] = 2
        with self.assertRaisesRegex(ToolError, "Cannot preserve"):
            self.call()
        self.assertEqual(self.store.posts, [])

    def assert_readback_mismatch(self, mutate, reason, *, changes=None):
        def save(req):
            receipt = self.store.save(req)
            mutate(self.store.rows[0], self.store.details[CODE])
            return receipt

        self.fake.routes["POST", fx.SAVE_TEMPLATE_PATH] = save
        result = self.apply(changes)
        self.assertIs(result["verified"], False)
        self.assertIsNone(result["saved"])
        self.assertRegex(" ".join(result["mismatches"]), reason)
        self.assertEqual(len(self.fake.calls("POST", fx.SAVE_TEMPLATE_PATH)), 1)

    def test_readback_rejects_conflicting_list_action_num(self):
        self.assert_readback_mismatch(lambda row, detail: row.update(actionNum=2), r"list actionNum.*2.*1")

    def test_readback_rejects_conflicting_detail_action_num(self):
        self.assert_readback_mismatch(lambda row, detail: detail.update(actionNum=2), r"detail actionNum.*2.*1")

    def test_readback_rejects_short_completion_method_csv(self):
        self.action["completionMethod"] = 1
        self.assert_readback_mismatch(
            lambda row, detail: detail["actionLibraryList"][0].update(completionMethod="1"),
            r"completionMethod.*'1'.*2 sets",
        )

    def test_readback_rejects_short_count_type_csv(self):
        self.action.update(completionMethod=1, countType=2)
        self.assert_readback_mismatch(
            lambda row, detail: detail["actionLibraryList"][0].update(countType="2"),
            r"countType.*'2'.*2 sets",
        )

    def test_readback_rejects_single_set_library_count_type_becoming_timed(self):
        self.action.update(completionMethod=1, countType=2, setsAndReps="12", weights="30.0",
                           level="0", leftRight="0", breakTime2="60")
        self.assert_readback_mismatch(
            lambda row, detail: detail["actionLibraryList"][0].update(countType="2"),
            r"countType.*timed",
            changes=[{**CHANGE, "weights": [9.5]}],
        )

    def test_readback_rejects_single_timed_set_becoming_library_count_type(self):
        timed = dict(self.action, sort=2, actionLibraryId=9000, completionMethod=1, countType="2",
                     setsAndReps="30", weights="0", level="0", leftRight="0", breakTime2="60", capacity=0)
        self.detail["actionLibraryList"].append(timed)
        self.store.rows[0]["actionNum"] = 2
        self.assert_readback_mismatch(
            lambda row, detail: detail["actionLibraryList"][1].update(countType=2), r"countType.*timed",
        )

    def test_readback_accepts_unchanged_single_set_count_types(self):
        self.action.update(completionMethod=1, countType=2, setsAndReps="12", weights="30.0",
                           level="0", leftRight="0", breakTime2="60")
        timed = dict(self.action, sort=2, actionLibraryId=9000, countType="2", setsAndReps="30",
                     weights="0", capacity=0)
        self.detail["actionLibraryList"].append(timed)
        self.store.rows[0]["actionNum"] = 2
        result = self.apply([{**CHANGE, "weights": [9.5]}])
        self.assertIs(result["verified"], True)
        self.assertIs(result["saved"], True)
        post, = self.store.posts
        self.assertEqual([a["countType"] for a in post["actionLibraryList"]], [2, "2"])

    def test_readback_accepts_missing_counts_and_library_integers(self):
        self.store.rows[0].pop("actionNum")
        self.action.update(completionMethod=1, countType=2)
        result = self.apply()
        self.assertIs(result["saved"], True)
        self.assertIs(result["verified"], True)
        sent, = self.store.posts[0]["actionLibraryList"]
        self.assertEqual((sent["completionMethod"], sent["countType"]), (1, 2))
        self.assertNotIn("actionNum", self.store.details[CODE])

    def test_readback_accepts_matching_counts_and_full_csv(self):
        self.action.update(completionMethod="1,1", countType="1,1")
        timed = dict(self.action, sort=2, actionLibraryId=9000, completionMethod="2,2", countType="2,2",
                     setsAndReps="30,45", weights="0,0", capacity=0)
        self.detail["actionLibraryList"].append(timed)
        self.store.rows[0]["actionNum"] = "2"

        def save(req):
            receipt = self.store.save(req)
            self.store.details[CODE]["actionNum"] = 2
            return receipt

        self.fake.routes["POST", fx.SAVE_TEMPLATE_PATH] = save
        result = self.apply()
        self.assertIs(result["saved"], True)
        self.assertIs(result["verified"], True)
        reps, time = self.store.posts[0]["actionLibraryList"]
        fields = ("setsAndReps", "completionMethod", "countType")
        self.assertEqual([reps[field] for field in fields], ["12,10", "1,1", "1,1"])
        self.assertEqual([time[field] for field in fields], ["30,45", "2,2", "2,2"])

    def test_readback_detects_unrequested_changes_without_retry(self):
        def corrupt(req):
            self.store.save(req)
            stored = self.store.details[CODE]
            stored["actionLibraryList"][0].update(setsAndReps="9,9", breakTime2="0,0", weights="9,40")
            stored["bgColor"] = 2
            return True

        self.fake.routes["POST", fx.SAVE_TEMPLATE_PATH] = corrupt
        result = self.apply()
        self.assertFalse(result["verified"])
        self.assertIsNone(result["saved"])
        for field in ("reps/seconds", "rest", "weights", "background"):
            self.assertIn(field, str(result["mismatches"]))
        self.assertEqual(len(self.store.posts), 1)
