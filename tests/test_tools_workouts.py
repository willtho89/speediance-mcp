from __future__ import annotations

import copy
import dataclasses
import json
import unittest

from mcp.server.mcpserver.exceptions import ToolError

from speediance_mcp.tools import workouts
from tests import fixtures as fx
from tests.helpers import CREDS, api_error, make_app


class TemplateStore:
    """Stateful fake of the template endpoints. `weight_divisor` simulates a server that shrinks loads."""

    def __init__(self, weight_divisor=1.0, kg_server=False):
        self.kg_server = kg_server
        self.rows = copy.deepcopy(fx.TEMPLATES)
        self.details = {fx.TEMPLATES[0]["code"]: copy.deepcopy(fx.TEMPLATE_9001)}
        self.next_id = 9002
        self.weight_divisor = weight_divisor
        self.posts = []

    def save(self, request):
        body = json.loads(request.content)
        self.posts.append(body)
        if "id" in body:
            row = next(r for r in self.rows if r["id"] == body["id"])
            row["name"] = body["name"]
        else:
            row = {"id": self.next_id, "code": f"{self.next_id:024d}", "name": body["name"],
                   "actionNum": len(body["actionLibraryList"]), "durationMinute": 20}
            self.rows.append(row)
            self.next_id += 1
        self.details[row["code"]] = {**body, "id": row["id"], "code": row["code"], "actionLibraryList": []}
        for i, sent in enumerate(body["actionLibraryList"], 1):
            stored = {**sent, "sort": i, "title": f"ex {i}"}
            divisor = self.weight_divisor
            if self.kg_server and int(sent.get("templatePresetId") or 0) <= 0:
                divisor *= 2.2
                if "capacity" in stored:
                    stored["capacity"] = float(stored["capacity"]) / 2.2
            if divisor != 1 and stored.get("weights"):
                stored["weights"] = ",".join(f"{float(w) / divisor:.12g}" for w in stored["weights"].split(","))
            self.details[row["code"]]["actionLibraryList"].append(stored)
        if self.kg_server:
            self.details[row["code"]]["totalCapacity"] = body["totalCapacity"] / 2.2
        return True

    def delete(self, request):
        target = int(request.url.params["ids"])
        self.rows = [r for r in self.rows if r["id"] != target]
        return True

    def routes(self):
        table = fx.standard_routes()
        table[("GET", fx.TEMPLATES_PATH)] = lambda req: self.rows
        table[("GET", fx.TEMPLATE_DETAIL_PATH)] = lambda req: self.details.get(req.url.params.get("code"))
        table[("POST", fx.SAVE_TEMPLATE_PATH)] = self.save
        table[("DELETE", fx.DELETE_TEMPLATE_PATH)] = self.delete
        return table


PUSH = [{"name": "bent over row", "sets": [{"reps": 8, "weight": 50}, {"reps": 8, "weight": 50}]},
        {"group_id": 600, "sets": [{"reps": 10, "weight": 20}, {"reps": 10, "weight": 20}]},
        {"name": "vita row", "sets": [{"seconds": 30, "level": 12}]}]


class TestWorkoutTools(unittest.TestCase):
    def test_rename_sends_both_rest_fields_from_legacy_prescription(self):
        store = TemplateStore()
        app, _ = make_app(self, store.routes())
        workouts.update_workout(app, "a" * 24, name="Renamed")
        action, = store.posts[0]["actionLibraryList"]
        self.assertEqual((action.get("breakTime"), action.get("breakTime2")), ("60,60", "60,60"))

    def test_rename_refuses_missing_rest_or_partial_exercise_list(self):
        for issue in ("rest", "count"):
            store = TemplateStore()
            if issue == "rest":
                store.details["a" * 24]["actionLibraryList"][0].pop("breakTime2")
            else:
                store.rows[0]["actionNum"] = 2
            app, _ = make_app(self, store.routes())
            with self.subTest(issue=issue), self.assertRaises(ToolError):
                workouts.update_workout(app, "a" * 24, name="Renamed")
            self.assertEqual(store.posts, [])

    def test_explicit_matched_direct_load_uses_customize_not_legacy_preset(self):
        store = TemplateStore()
        store.details["a" * 24]["actionLibraryList"][0]["templatePresetId"] = 1
        app, _ = make_app(self, store.routes())
        workouts.update_workout(app, "a" * 24, exercises=[{"group_id": 321, "sets": [
            {"reps": 12, "weight": 30}, {"reps": 10, "weight": 40}]}])
        self.assertEqual(store.posts[0]["actionLibraryList"][0]["templatePresetId"], -1)

    def test_unknown_mode_is_not_posted_for_a_new_set(self):
        store = TemplateStore()
        app, _ = make_app(self, store.routes())
        with self.assertRaisesRegex(ToolError, "mode must be"):
            workouts.create_workout(app, "New", [{"group_id": 321, "sets": [{"reps": 8, "weight": 30, "mode": 99}]}])
        self.assertEqual(store.posts, [])

    def test_update_does_not_verify_detail_with_wrong_or_missing_identity(self):
        for overrides in ({"id": 98765}, {"id": None, "code": None}):
            with self.subTest(overrides=overrides):
                store = TemplateStore()
                routes = store.routes()
                path = ("GET", fx.TEMPLATE_DETAIL_PATH)
                original = routes[path]

                def detail(request, original=original, overrides=overrides, store=store):
                    row = original(request)
                    return {**row, **overrides} if store.posts else row

                routes[path] = detail
                app, _ = make_app(self, routes)
                result = workouts.update_workout(app, "a" * 24, name="Renamed")
                self.assertFalse(result["verified"])
                self.assertIn("id", " ".join(result["mismatches"]))

    def test_list_and_get(self):
        store = TemplateStore()
        app, _ = make_app(self, store.routes())
        listed = workouts.list_my_workouts(app)
        self.assertEqual(listed["slots"], {"used": 1, "limit": None, "left": None})
        got = workouts.get_workout(app, "a" * 24)
        self.assertEqual(got["exercises"][0]["kind"], "reps")
        self.assertEqual(got["exercises"][0]["sets"][0],
                         {"reps": 12, "weight": 30.0, "side": None, "rest": 60, "mode": "standard"})
        with self.assertRaises(ToolError):
            workouts.get_workout(app, "nope")

    def test_create_verified(self):
        store = TemplateStore()
        app, _ = make_app(self, store.routes())
        got = workouts.create_workout(app, "Push", PUSH)
        self.assertTrue(got["verified"])
        self.assertEqual((got["id"], got["exercises"]), (9002, 3))
        actions = store.posts[0]["actionLibraryList"]
        self.assertEqual((actions[0]["actionLibraryId"], actions[0]["weights"]), (3210, "50.0,50.0"))
        self.assertEqual(actions[1]["leftRight"], "1,2")
        self.assertEqual(actions[2]["level"], "12")

    def test_create_rejects_malformed_inventory_before_saving(self):
        for invalid in ([None], [None, {"id": 8000, "code": "other", "name": "Other"}],
                        [{"code": "a" * 24, "name": "Pull Day"}]):
            with self.subTest(invalid=invalid):
                store = TemplateStore()
                routes = store.routes()
                saves = []

                def accept_without_creating(request, saves=saves):
                    saves.append(request)
                    return True

                routes[("GET", fx.TEMPLATES_PATH)] = (
                    lambda _, store=store, saves=saves, invalid=invalid: store.rows if saves else invalid
                )
                routes[("POST", fx.SAVE_TEMPLATE_PATH)] = accept_without_creating
                app, fake = make_app(self, routes)
                exercises = [{"group_id": 321, "sets": [{"reps": 12, "weight": 30}, {"reps": 10, "weight": 40}]}]
                with self.assertRaisesRegex(ToolError, "invalid workout template list"):
                    workouts.create_workout(app, "Pull Day", exercises)
                self.assertFalse([request for request in fake.requests if request.method == "POST"])

    def test_create_does_not_verify_from_malformed_read_back(self):
        for malformed in ([None], [{"name": "No identity"}]):
            with self.subTest(malformed=malformed):
                store = TemplateStore()
                routes = store.routes()
                routes[("GET", fx.TEMPLATES_PATH)] = (
                    lambda _, store=store, malformed=malformed: store.rows + (malformed if store.posts else [])
                )
                app, fake = make_app(self, routes)
                with self.assertRaisesRegex(ToolError, "check list_my_workouts before retrying"):
                    workouts.create_workout(app, "Push", PUSH[:1])
                self.assertEqual(len(fake.calls("POST", fx.SAVE_TEMPLATE_PATH)), 1)
                self.assertFalse(fake.calls("GET", fx.TEMPLATE_DETAIL_PATH))

    def test_create_verifies_after_a_valid_empty_inventory(self):
        store = TemplateStore()
        store.rows.clear()
        app, fake = make_app(self, store.routes())
        result = workouts.create_workout(app, "First workout", PUSH[:1])
        self.assertTrue(result["verified"])
        self.assertEqual(result["id"], 9002)
        self.assertEqual(len(fake.calls("POST", fx.SAVE_TEMPLATE_PATH)), 1)

    def test_create_does_not_count_an_existing_code_as_new_if_its_id_changes(self):
        store = TemplateStore()
        routes = store.routes()

        def reinsert_without_creating(request):
            store.rows[0]["id"] = store.details["a" * 24]["id"] = 9002
            return True

        routes[("POST", fx.SAVE_TEMPLATE_PATH)] = reinsert_without_creating
        app, fake = make_app(self, routes)
        exercises = [{"group_id": 321, "sets": [{"reps": 12, "weight": 30}, {"reps": 10, "weight": 40}]}]
        with self.assertRaisesRegex(ToolError, "check list_my_workouts before retrying"):
            workouts.create_workout(app, "Pull Day", exercises)
        self.assertEqual(len(fake.calls("POST", fx.SAVE_TEMPLATE_PATH)), 1)

    def test_create_resolves_variants_under_a_string_group_id(self):
        for pinned in ({}, {"actionLibraryId": 3210}):
            with self.subTest(pinned=pinned):
                store = TemplateStore()
                routes = store.routes()
                routes[("GET", "/api/app/actionLibraryGroup/list")] = [{**fx.LIBRARY[0], "id": "321"}]
                app, _ = make_app(self, routes)
                spec = {"group_id": 321, "sets": [{"reps": 8, "weight": 50}], **pinned}
                result = workouts.create_workout(app, "Typed row", [spec])
                self.assertTrue(result["verified"])
                (action,) = store.posts[0]["actionLibraryList"]
                self.assertEqual(action["actionLibraryId"], 3210)
                self.assertIs(type(workouts.get_workout(app, result["code"])["exercises"][0]["groupId"]), int)

    def test_create_rejects_duplicate_normalized_group_ids(self):
        store = TemplateStore()
        routes = store.routes()
        second = {**fx.LIBRARY[0], "id": "321", "actionLibraryList": [{"id": 3211}]}
        routes[("GET", "/api/app/actionLibraryGroup/list")] = [fx.LIBRARY[0], second]
        app, fake = make_app(self, routes)
        spec = {"group_id": 321, "sets": [{"reps": 8, "weight": 50}]}
        with self.assertRaisesRegex(ToolError, "multiple library rows"):
            workouts.create_workout(app, "Ambiguous ID", [spec])
        self.assertFalse(fake.calls("POST", fx.SAVE_TEMPLATE_PATH))

    def test_create_flags_avoided_exercises(self):
        store = TemplateStore()
        app, _ = make_app(self, store.routes())
        app.memory.mark_exercise(600, "avoided", "Single Arm Cable Row", reason="left shoulder")
        got = workouts.create_workout(app, "Push", PUSH)
        self.assertEqual(got["avoidedExercises"],
                         [{"groupId": 600, "name": "Single Arm Cable Row", "reason": "left shoulder"}])
        self.assertIn("Single Arm Cable Row", got["avoidedWarning"])
        self.assertIn("Tell the user", got["avoidedWarning"])

    def test_create_no_avoided_key_when_nothing_avoided(self):
        store = TemplateStore()
        app, _ = make_app(self, store.routes())
        got = workouts.create_workout(app, "Push", PUSH)
        self.assertNotIn("avoidedExercises", got)
        self.assertNotIn("avoidedWarning", got)

    def test_create_carries_hard_constraints_and_legacy_unreviewed(self):
        store = TemplateStore()
        app, _ = make_app(self, store.routes())
        hard = app.memory.remember_fact("No overhead pressing", kind="constraint", severity="hard",
                                        category="injury")["fact"]
        app.memory.remember_fact("Prefers cables", kind="preference", category="equipment")
        app.memory._db.execute("INSERT INTO facts (fact, category, created_at) VALUES "
                               "('Knee tweak', 'injury', '2026-08-01T10:00:00Z')")
        app.memory._db.commit()
        app.memory.migrate_legacy()
        got = workouts.create_workout(app, "Push", PUSH)
        self.assertEqual(got["hardConstraints"], [{"id": hard["id"], "text": "No overhead pressing"}])
        self.assertEqual([(f["text"], f["category"]) for f in got["legacyUnreviewed"]], [("Knee tweak", "injury")])
        self.assertEqual(set(got["legacyUnreviewed"][0]), {"id", "text", "category", "createdAt"})
        self.assertIn("Re-check these against the workout before telling the user it's done.",
                      workouts.create_workout.__doc__)

    def test_create_no_constraint_keys_when_there_are_none(self):
        store = TemplateStore()
        app, _ = make_app(self, store.routes())
        app.memory.remember_fact("Keep it short", kind="constraint", severity="soft", category="schedule")
        got = workouts.create_workout(app, "Push", PUSH)
        self.assertNotIn("hardConstraints", got)
        self.assertNotIn("legacyUnreviewed", got)

    def test_create_flags_shrunken_weights(self):
        store = TemplateStore(weight_divisor=2.2)
        app, _ = make_app(self, store.routes())
        got = workouts.create_workout(app, "Push", PUSH[:1])
        self.assertFalse(got["verified"])
        self.assertIn("weights", got["mismatches"][0])
        self.assertIn("warning", got)

    def test_ambiguous_name_writes_nothing(self):
        store = TemplateStore()
        app, fake = make_app(self, store.routes())
        with self.assertRaises(ToolError):
            workouts.create_workout(app, "Push", [{"name": "row", "sets": [{"reps": 8, "weight": 50}]}])
        self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_bad_sets_write_nothing(self):
        store = TemplateStore()
        app, fake = make_app(self, store.routes())
        with self.assertRaises(ToolError):
            workouts.create_workout(app, "Push", [{"name": "vita row", "sets": [{"seconds": 30}]}])
        self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_server_rejection_passes_through(self):
        store = TemplateStore()
        routes = store.routes()
        routes[("POST", fx.SAVE_TEMPLATE_PATH)] = api_error(5001, "Template limit reached")
        app, _ = make_app(self, routes)
        with self.assertRaises(ToolError) as cm:
            workouts.create_workout(app, "Push", PUSH[:1])
        self.assertIn("Template limit reached", str(cm.exception))
        self.assertIn("custom-workout limit", str(cm.exception))
        self.assertIn("ask the user before deleting", str(cm.exception))

    def test_rename_rebuilds_from_stored_detail(self):
        store = TemplateStore()
        app, _ = make_app(self, store.routes())
        got = workouts.update_workout(app, "a" * 24, name="Pull Day v2")
        self.assertTrue(got["verified"])
        body = store.posts[0]
        self.assertEqual((body["id"], body["name"]), (9001, "Pull Day v2"))
        self.assertEqual(body["actionLibraryList"][0]["setsAndReps"], "12,10")

    def test_update_with_new_exercises(self):
        store = TemplateStore()
        app, _ = make_app(self, store.routes())
        workouts.update_workout(app, "a" * 24, exercises=PUSH[:1])
        self.assertEqual(store.posts[0]["name"], "Pull Day")
        self.assertEqual(store.posts[0]["actionLibraryList"][0]["setsAndReps"], "8,8")

    def test_update_flags_avoided_exercises(self):
        store = TemplateStore()
        app, _ = make_app(self, store.routes())
        app.memory.mark_exercise(600, "avoided", "Single Arm Cable Row", reason="left shoulder")
        got = workouts.update_workout(app, "a" * 24, exercises=PUSH)
        self.assertEqual(got["avoidedExercises"],
                         [{"groupId": 600, "name": "Single Arm Cable Row", "reason": "left shoulder"}])
        self.assertIn("Tell the user", got["avoidedWarning"])

    def test_update_carries_hard_constraints(self):
        store = TemplateStore()
        app, _ = make_app(self, store.routes())
        hard = app.memory.remember_fact("No overhead pressing", kind="constraint", severity="hard",
                                        category="injury")["fact"]
        got = workouts.update_workout(app, "a" * 24, name="Pull Day v2")
        self.assertEqual(got["hardConstraints"], [{"id": hard["id"], "text": "No overhead pressing"}])
        self.assertNotIn("legacyUnreviewed", got)
        self.assertIn("Re-check these against the workout before telling the user it's done.",
                      workouts.update_workout.__doc__)

    def test_update_no_avoided_key_when_nothing_avoided(self):
        store = TemplateStore()
        app, _ = make_app(self, store.routes())
        got = workouts.update_workout(app, "a" * 24, name="Pull Day v2")
        self.assertNotIn("avoidedExercises", got)
        self.assertNotIn("avoidedWarning", got)

    def test_delete(self):
        store = TemplateStore()
        app, fake = make_app(self, store.routes())
        self.assertEqual(workouts.delete_workout(app, "a" * 24), {"deleted": True, "code": "a" * 24, "name": "Pull Day"})
        self.assertEqual(fake.calls("DELETE", fx.DELETE_TEMPLATE_PATH)[0].url.params["ids"], "9001")
        with self.assertRaises(ToolError):
            workouts.delete_workout(app, "a" * 24)

    def test_numeric_id_handle(self):
        store = TemplateStore()
        app, _ = make_app(self, store.routes())
        self.assertEqual(workouts.delete_workout(app, 9001)["code"], "a" * 24)

    def test_bad_weights_write_nothing(self):
        store = TemplateStore()
        app, fake = make_app(self, store.routes())
        for weight in ("50 lb", None, float("nan"), True, 22.25):
            with self.assertRaises(ToolError):
                workouts.create_workout(app, "Push", [{"name": "row", "sets": [{"reps": 8, "weight": weight}]}])
        self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_create_row_never_appears_raises_and_posts_once(self):
        store = TemplateStore()
        routes = store.routes()
        posts = []

        def swallow(request):
            posts.append(request)
            return True  # server accepts the save, but the row never shows up in the list

        routes[("POST", fx.SAVE_TEMPLATE_PATH)] = swallow
        app, fake = make_app(self, routes)
        with self.assertRaises(ToolError):
            workouts.create_workout(app, "Push", PUSH[:1])
        self.assertEqual(len(fake.calls("POST", fx.SAVE_TEMPLATE_PATH)), 1)

    def test_update_happy_path_keeps_code_and_verifies(self):
        store = TemplateStore()
        app, _ = make_app(self, store.routes())
        got = workouts.update_workout(app, "a" * 24, name="Pull Day v2")
        self.assertTrue(got["verified"])
        self.assertEqual(got["code"], "a" * 24)

    def test_update_turns_into_create_flags_new_template(self):
        store = TemplateStore()
        routes = store.routes()
        original_save = routes[("POST", fx.SAVE_TEMPLATE_PATH)]

        def save_as_create(request):
            body = json.loads(request.content)
            body.pop("id", None)
            fake_request = type("FakeRequest", (), {"content": json.dumps(body).encode()})()
            return original_save(fake_request)

        routes[("POST", fx.SAVE_TEMPLATE_PATH)] = save_as_create
        app, _ = make_app(self, routes)
        got = workouts.update_workout(app, "a" * 24, name="Pull Day v2")
        self.assertFalse(got["verified"])
        self.assertTrue(any("new template" in m for m in got["mismatches"]))

    def test_update_that_reissues_the_id_under_the_same_code_is_verified(self):
        # Live behaviour (2026-09-27): an edit re-inserts the row, so the template keeps its
        # code but gets a NEW numeric id. That is an in-place edit, not a duplicate.
        store = TemplateStore()
        routes = store.routes()
        original_save = routes[("POST", fx.SAVE_TEMPLATE_PATH)]

        def save_reissuing_id(request):
            result = original_save(request)
            row = next(r for r in store.rows if r["code"] == "a" * 24)
            store.details[row["code"]]["id"] = row["id"] = 9999
            return result

        routes[("POST", fx.SAVE_TEMPLATE_PATH)] = save_reissuing_id
        app, _ = make_app(self, routes)
        got = workouts.update_workout(app, "a" * 24, name="Pull Day v2")
        self.assertTrue(got["verified"], got.get("mismatches"))
        self.assertEqual(got["code"], "a" * 24)
        self.assertEqual(len(store.rows), 1)

    def test_rename_ignored_by_server_flags_mismatch(self):
        store = TemplateStore()
        routes = store.routes()

        def save_ignore_name(request):
            body = json.loads(request.content)
            body["name"] = "Pull Day"  # server silently keeps the old name
            fake_request = type("FakeRequest", (), {"content": json.dumps(body).encode()})()
            return store.save(fake_request)

        routes[("POST", fx.SAVE_TEMPLATE_PATH)] = save_ignore_name
        app, _ = make_app(self, routes)
        got = workouts.update_workout(app, "a" * 24, name="Pull Day v2")
        self.assertFalse(got["verified"])
        self.assertTrue(any("Pull Day v2" in m for m in got["mismatches"]))

    def test_rebuild_vita_empty_level_raises_before_write(self):
        store = TemplateStore()
        store.rows.append({"id": 9050, "code": "b" * 24, "name": "Vita Day", "actionNum": 1, "durationMinute": 10})
        store.details["b" * 24] = {
            "id": 9050, "code": "b" * 24, "name": "Vita Day", "durationMinute": 10,
            "actionLibraryList": [{"sort": 1, "title": "Vita Row", "actionLibraryId": 7000,
                                   "templatePresetId": -1, "setsAndReps": "30", "weights": "0", "level": "",
                                   "leftRight": "0", "breakTime2": "60"}],
        }
        app, fake = make_app(self, store.routes())
        with self.assertRaises(ToolError):
            workouts.update_workout(app, "b" * 24, name="Vita Day v2")
        self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_sport_mode_preserved_through_rename(self):
        store = TemplateStore()
        detail = copy.deepcopy(fx.TEMPLATE_9001)
        detail["actionLibraryList"][0]["sportMode"] = "3,3"
        detail["actionLibraryList"][0]["selectCompletionMethod"] = "4,4"
        store.details[fx.TEMPLATES[0]["code"]] = detail
        app, _ = make_app(self, store.routes())
        workouts.update_workout(app, "a" * 24, name="Pull Day v2")
        body = store.posts[0]
        self.assertEqual(body["actionLibraryList"][0]["sportMode"], "3,3")
        self.assertEqual(body["actionLibraryList"][0]["selectCompletionMethod"], "4,4")

    def test_update_exercises_only_preserves_long_existing_name_verbatim(self):
        store = TemplateStore()
        long_name = f"  {'x' * 90}  "  # existing names are neither trimmed nor limited to MAX_NAME
        for row in store.rows:
            if row["code"] == "a" * 24:
                row["name"] = long_name
        store.details["a" * 24]["name"] = long_name
        app, fake = make_app(self, store.routes())
        got = workouts.update_workout(app, "a" * 24, exercises=PUSH[:1])
        post, = store.posts
        self.assertEqual(post["name"], long_name)
        self.assertEqual(len(fake.calls("POST", fx.SAVE_TEMPLATE_PATH)), 1)
        self.assertTrue(got["verified"])

    def test_explicit_rename_does_not_depend_on_list_names(self):
        store = TemplateStore()
        row = store.rows[0]
        row.pop("name")
        routes = store.routes()
        original = routes[("GET", fx.TEMPLATES_PATH)]

        def list_with_changed_name(request):
            rows = copy.deepcopy(original(request))
            if not store.posts:
                row["name"] = "Edited elsewhere"
            return rows

        routes[("GET", fx.TEMPLATES_PATH)] = list_with_changed_name
        app, fake = make_app(self, routes)
        got = workouts.update_workout(app, row["code"], name="  Requested name  ")
        post, = store.posts
        self.assertEqual(post["name"], "Requested name")
        self.assertEqual(len(fake.calls("POST", fx.SAVE_TEMPLATE_PATH)), 1)
        self.assertTrue(got["verified"])

    def test_rest_seconds_zero_is_honoured(self):
        store = TemplateStore()
        app, _ = make_app(self, store.routes())
        exercises = [{"name": "bent over row", "rest_seconds": 0,
                      "sets": [{"reps": 8, "weight": 50}, {"reps": 8, "weight": 50}]}]
        workouts.create_workout(app, "Push", exercises)
        self.assertEqual(store.posts[0]["actionLibraryList"][0]["breakTime2"], "0,0")

    def test_non_numeric_group_id_raises_tool_error(self):
        store = TemplateStore()
        app, fake = make_app(self, store.routes())
        with self.assertRaises(ToolError):
            workouts.create_workout(app, "Push", [{"group_id": "abc", "sets": [{"reps": 8, "weight": 50}]}])
        self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_non_numeric_rest_seconds_raises_tool_error(self):
        store = TemplateStore()
        app, fake = make_app(self, store.routes())
        exercises = [{"name": "bent over row", "rest_seconds": "soon",
                      "sets": [{"reps": 8, "weight": 50}]}]
        with self.assertRaises(ToolError):
            workouts.create_workout(app, "Push", exercises)
        self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])


KG_CREDS = dataclasses.replace(CREDS, unit="kg")


class TestSetModesAndKgWrites(unittest.TestCase):
    def test_create_with_modes_on_kg_account(self):
        store = TemplateStore(kg_server=True)
        app, _ = make_app(self, store.routes(), creds=KG_CREDS)
        sets = [{"reps": 12, "weight": 20}, {"reps": 12, "weight": 22, "mode": "chain"},
                {"reps": 12, "weight": 7, "mode": "eccentric"}]
        got = workouts.create_workout(app, "Modes", [{"name": "bent over row", "sets": sets}])
        self.assertTrue(got["verified"], got.get("mismatches"))
        action = store.posts[0]["actionLibraryList"][0]
        self.assertEqual((action["templatePresetId"], action["sportMode"]), (-1, "1,2,3"))
        self.assertEqual(action["weights"], "44,48.4,15.4")
        read = workouts.get_workout(app, got["code"])["exercises"][0]
        self.assertEqual(read["presetName"], "Customize")
        self.assertEqual([(s["weight"], s["mode"]) for s in read["sets"]],
                         [(20.0, "standard"), (22.0, "chain"), (7.0, "eccentric")])

    def test_kg_half_kilo_below_10_is_saved(self):
        store = TemplateStore(kg_server=True)
        app, _ = make_app(self, store.routes(), creds=KG_CREDS)
        sets = [{"reps": 12, "weight": w} for w in (8.5, 7.5, 9.5, 0.5)]
        got = workouts.create_workout(app, "Raise", [{"name": "bent over row", "sets": sets}])
        self.assertTrue(got["verified"], got.get("mismatches"))
        read = workouts.get_workout(app, got["code"])["exercises"][0]
        self.assertEqual([s["weight"] for s in read["sets"]], [8.5, 7.5, 9.5, 0.5])

    def test_kg_truncation_is_reported_but_not_verified(self):
        store = TemplateStore(kg_server=True)
        routes = store.routes()
        def truncated(request):
            store.save(request)
            code = store.rows[-1]["code"]
            store.details[code]["actionLibraryList"][0]["weights"] = "8"
            return True
        routes[("POST", fx.SAVE_TEMPLATE_PATH)] = truncated
        app, _ = make_app(self, routes, creds=KG_CREDS)
        sets = [{"reps": 12, "weight": 8.5}]
        got = workouts.create_workout(app, "Raise", [{"name": "bent over row", "sets": sets}])
        self.assertFalse(got["verified"])
        self.assertIn("asked 8.5 kg, saved 8 kg", got["roundedLoads"][0])

    def test_kg_off_grid_load_is_refused_before_any_write(self):
        store = TemplateStore(kg_server=True)
        app, fake = make_app(self, store.routes(), creds=KG_CREDS)
        for weight, expected in ((22.5, "use 22 or 23"), (10.5, "use 10 or 11"), (9.3, "use 9 or 9.5"),
                                 (101, "maximum is 100")):
            with self.subTest(weight=weight), self.assertRaises(ToolError) as caught:
                workouts.create_workout(app, "Modes", [{"name": "bent over row",
                                                        "sets": [{"reps": 8, "weight": weight}]}])
            self.assertIn(expected, str(caught.exception))
        self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_lb_half_pound_still_allowed(self):
        store = TemplateStore()
        app, _ = make_app(self, store.routes())
        got = workouts.create_workout(app, "Half", [{"name": "bent over row", "sets": [{"reps": 8, "weight": 22.5}]}])
        self.assertTrue(got["verified"])

    def test_rename_on_kg_account_keeps_training_preset_and_loads(self):
        store = TemplateStore(kg_server=True)
        detail = copy.deepcopy(fx.TEMPLATE_9001)
        detail["actionLibraryList"][0]["sportMode"] = "1,3"
        store.details[fx.TEMPLATES[0]["code"]] = detail
        app, _ = make_app(self, store.routes(), creds=KG_CREDS)
        got = workouts.update_workout(app, "a" * 24, name="Pull Day v2")
        self.assertTrue(got["verified"], got.get("mismatches"))
        action = store.posts[0]["actionLibraryList"][0]
        self.assertEqual((action["templatePresetId"], action["sportMode"], action["weights"]), (-1, "1,3", "66,88"))

    def test_bad_mode_writes_nothing(self):
        store = TemplateStore()
        app, fake = make_app(self, store.routes())
        with self.assertRaises(ToolError) as caught:
            workouts.create_workout(app, "Modes", [{"name": "bent over row",
                                                    "sets": [{"reps": 8, "weight": 20, "mode": "drop set"}]}])
        self.assertIn("mode", str(caught.exception))
        self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])


class TestUpdateWorkoutReadback(unittest.TestCase):
    def update_with_readback(self, store, overrides_by_position, **kwargs):
        routes = store.routes()
        path = ("GET", fx.TEMPLATE_DETAIL_PATH)
        original = routes[path]

        def detail(request):
            row = original(request)
            if not store.posts:
                return row
            row = copy.deepcopy(row)
            for position, overrides in overrides_by_position.items():
                row["actionLibraryList"][position].update(overrides)
            return row

        routes[path] = detail
        app, fake = make_app(self, routes)
        result = workouts.update_workout(app, fx.TEMPLATES[0]["code"], **kwargs)
        self.assertEqual(len(fake.calls("POST", fx.SAVE_TEMPLATE_PATH)), 1)
        return result

    def test_rename_detects_truncated_completion_fields(self):
        for field, readback in (("countType", "2"), ("completionMethod", "1")):
            with self.subTest(field=field):
                store = TemplateStore()
                store.details[fx.TEMPLATES[0]["code"]]["actionLibraryList"][0].update(completionMethod=1, countType=2)
                result = self.update_with_readback(store, {0: {field: readback}}, name="Renamed")
                self.assertEqual(result["verified"], False, result)
                self.assertEqual(result["mismatches"], [f"ex 1: stored {field} {readback!r} is invalid for 2 sets"])

    def test_rename_detects_single_set_time_semantics_in_both_directions(self):
        for original, readback in ((2, "2"), ("2", 2)):
            with self.subTest(original=original):
                store = TemplateStore()
                store.details[fx.TEMPLATES[0]["code"]]["actionLibraryList"][0].update(
                    setsAndReps="12", weights="30.0", level="0", leftRight="0", breakTime2="60",
                    completionMethod=1, countType=original,
                )
                result = self.update_with_readback(store, {0: {"countType": readback}}, name="Renamed")
                self.assertEqual(result["verified"], False, result)
                self.assertEqual(result["mismatches"], [
                    f"ex 1: countType changed timed-set meaning (sent {original!r}, stored {readback!r})",
                ])

    def test_rename_detects_single_set_completion_field_form_change(self):
        for field in ("completionMethod", "countType"):
            with self.subTest(field=field):
                store = TemplateStore()
                store.details[fx.TEMPLATES[0]["code"]]["actionLibraryList"][0].update(
                    setsAndReps="12", weights="30.0", level="0", leftRight="0", breakTime2="60",
                    completionMethod=1, countType=1,
                )
                result = self.update_with_readback(store, {0: {field: "1"}}, name="Renamed")
                self.assertEqual(result["verified"], False, result)
                self.assertEqual(result["mismatches"], [f"ex 1: {field} changed field form (sent 1, stored '1')"])

    def test_rename_verifies_unchanged_integer_and_complete_csv(self):
        for completion, count in ((1, 2), ("1,1", "1,1")):
            with self.subTest(completion=completion, count=count):
                store = TemplateStore()
                store.details[fx.TEMPLATES[0]["code"]]["actionLibraryList"][0].update(
                    completionMethod=completion, countType=count,
                )
                result = self.update_with_readback(store, {}, name="Renamed")
                self.assertTrue(result["verified"], result)
                sent, = store.posts[0]["actionLibraryList"]
                self.assertEqual((sent["completionMethod"], sent["countType"]), (completion, count))

    def test_mixed_update_checks_only_the_preserved_prescription(self):
        # The replacement has the same variant as the preserved row but a different prescription.
        kept = {"actionLibraryId": 3210, "sets": [{"reps": 12, "weight": 30}, {"reps": 10, "weight": 40}]}
        replacement = {"actionLibraryId": 3210, "sets": [{"reps": 8, "weight": 50}]}
        for changed in ({}, {"countType": "2"}, {"completionMethod": "1"}):
            with self.subTest(changed=changed):
                store = TemplateStore()
                actions = store.details[fx.TEMPLATES[0]["code"]]["actionLibraryList"]
                actions[0].update(completionMethod=1, countType=2)
                actions.append(dict(actions[0], sort=2, weights="35.0,45.0"))
                store.rows[0]["actionNum"] = 2
                result = self.update_with_readback(
                    store, {0: {"countType": 2}, 1: {"completionMethod": 1}, 2: changed},
                    exercises=[PUSH[2], replacement, kept],
                )
                new, replaced, preserved = store.posts[0]["actionLibraryList"]
                self.assertEqual((new["countType"], replaced["completionMethod"], preserved["countType"]), ("2", "1", 2))
                self.assertEqual(result["verified"], not changed, result)
                self.assertEqual(result.get("mismatches", []), [
                    f"ex 3: stored {field} {value!r} is invalid for 2 sets" for field, value in changed.items()
                ])


class TestRebuildRefusesPresetLoads(unittest.TestCase):
    def store_with(self, **action_overrides):
        store = TemplateStore()
        detail = copy.deepcopy(fx.TEMPLATE_9001)
        detail["actionLibraryList"][0].update(action_overrides)
        store.details[fx.TEMPLATES[0]["code"]] = detail
        return store

    def assert_refused(self, store):
        app, fake = make_app(self, store.routes())
        with self.assertRaises(ToolError) as cm:
            workouts.update_workout(app, "a" * 24, name="Pull Day v2")
        self.assertIn("pass the full exercises list", str(cm.exception))
        self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])
        return str(cm.exception)

    def test_app_preset_load_refuses_rename(self):
        message = self.assert_refused(self.store_with(templatePresetId=8, weights="0,0"))
        self.assertIn("preset", message)

    def test_app_preset_refuses_even_with_weights(self):
        self.assert_refused(self.store_with(templatePresetId=8))

    def test_missing_or_malformed_weight_refuses_rename(self):
        for weights in ("", "30.0,", "30.0,no"):
            with self.subTest(weights=weights):
                self.assert_refused(self.store_with(weights=weights))

    def test_explicit_presets_still_rebuild(self):
        for preset in (-1, 0, 1, None):
            with self.subTest(preset=preset):
                store = self.store_with(templatePresetId=preset)
                app, _ = make_app(self, store.routes())
                workouts.update_workout(app, "a" * 24, name="Pull Day v2")
                self.assertEqual(len(store.posts), 1)


class TestExactPreservation(unittest.TestCase):
    def set_up_store(self, *, kg=False):
        store = TemplateStore(kg_server=kg)
        action = store.details["a" * 24]["actionLibraryList"][0]
        action.update(groupId=321, templatePresetId=3, weights="31.75,40.125", counterweight2="17,17",
                      counterweight="44,45", breakTime="20,30", completionMethod="4,4", countType="3,3",
                      selectCompletionMethod="0,0", sportMode="3,2", capacity=782.25)
        return store, copy.deepcopy(action)

    def test_rename_keeps_the_original_positive_preset_and_wire_fields(self):
        store, before = self.set_up_store(kg=True)
        app, _ = make_app(self, store.routes(), creds=KG_CREDS)
        result = workouts.update_workout(app, "a" * 24, name="New name")
        self.assertTrue(result["verified"], result.get("mismatches"))
        sent = store.posts[0]["actionLibraryList"][0]
        self.assertEqual({k: sent[k] for k in before if k not in ("sort", "title")},
                         {k: v for k, v in before.items() if k not in ("sort", "title")})

    def test_rename_keeps_legacy_direct_zero_and_precision(self):
        store, _ = self.set_up_store()
        store.details["a" * 24]["actionLibraryList"][0].update(templatePresetId=-1, weights="0,37.125",
                                                               counterweight2="", counterweight="")
        app, _ = make_app(self, store.routes())
        result = workouts.update_workout(app, "a" * 24, name="New name")
        self.assertTrue(result["verified"], result.get("mismatches"))
        self.assertEqual(workouts.get_workout(app, result["code"])["exercises"][0]["sets"][1]["weight"], 37.125)

    def test_rename_refuses_stored_kg_direct_load_that_would_be_truncated(self):
        store, _ = self.set_up_store(kg=True)
        store.details["a" * 24]["actionLibraryList"][0].update(templatePresetId=-1, weights="0,37.5",
                                                               counterweight2="", counterweight="")
        app, fake = make_app(self, store.routes(), creds=KG_CREDS)
        with self.assertRaisesRegex(ToolError, "whole kg"):
            workouts.update_workout(app, "a" * 24, name="New name")
        self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_reordered_round_trip_keeps_unedited_prescription(self):
        store, before = self.set_up_store(kg=True)
        app, _ = make_app(self, store.routes(), creds=KG_CREDS)
        saved = workouts.get_workout(app, "a" * 24)["exercises"]
        result = workouts.update_workout(app, "a" * 24, exercises=[PUSH[2], *saved])
        self.assertTrue(result["verified"], result.get("mismatches"))
        sent = store.posts[0]["actionLibraryList"][1]
        self.assertEqual({k: sent[k] for k in before if k not in ("sort", "title")},
                         {k: v for k, v in before.items() if k not in ("sort", "title")})

    def test_same_variant_with_distinct_hidden_settings_is_ambiguous(self):
        store, second = self.set_up_store()
        second.update(counterweight="90,90", sort=2)
        store.details["a" * 24]["actionLibraryList"].append(second)
        app, fake = make_app(self, store.routes())
        current = workouts.get_workout(app, "a" * 24)["exercises"]
        with self.assertRaisesRegex(ToolError, "ambiguous"):
            workouts.update_workout(app, "a" * 24, exercises=current)
        self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_changed_movement_drops_counterweight_and_reports_it(self):
        store, _ = self.set_up_store()
        app, _ = make_app(self, store.routes())
        result = workouts.update_workout(app, "a" * 24, exercises=PUSH[:1])
        sent = store.posts[0]["actionLibraryList"][0]
        self.assertEqual((sent["templatePresetId"], sent["counterweight2"], sent["counterweight"]), (-1, "", ""))
        self.assertEqual(result["counterweightDropped"], ["Barbell Bent Over Row"])

    def test_missing_detail_prevents_an_exercise_list_update(self):
        store = TemplateStore()
        store.details.clear()
        app, fake = make_app(self, store.routes())
        with self.assertRaisesRegex(ToolError, "no detail"):
            workouts.update_workout(app, "a" * 24, exercises=PUSH[:1])
        self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_round_trip_cannot_silently_replace_a_missing_stored_weight_with_zero(self):
        store = TemplateStore()
        store.details["a" * 24]["actionLibraryList"][0]["weights"] = "30,"
        app, fake = make_app(self, store.routes())
        current = workouts.get_workout(app, "a" * 24)["exercises"]
        with self.assertRaisesRegex(ToolError, "stored weights"):
            workouts.update_workout(app, "a" * 24, exercises=current)
        self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_invalid_integer_fields_do_not_reach_post(self):
        store = TemplateStore()
        app, fake = make_app(self, store.routes())
        for overrides, set_overrides in (({"actionLibraryId": 3210.5}, {}), ({"rest_seconds": 7.5}, {}),
                                         ({"group_id": True}, {}), ({}, {"rest": "junk"}),
                                         ({"selectCompletionMethod": "1,2"}, {})):
            with self.subTest(overrides=overrides, set_overrides=set_overrides), self.assertRaises(ToolError):
                workouts.create_workout(app, "Invalid", [{"name": "bent over row", **overrides,
                                         "sets": [{"reps": 8, "weight": 50, **set_overrides}]}])
        self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])


class TestRoundTripKeepsStoredMovement(unittest.TestCase):
    """get_workout -> edit -> update_workout must not swap an untouched movement's variant or its
    completion setting (seen live 2026-10-05: a "Chest Stretch" came back as a different exercise,
    and timed movements' selectCompletionMethod went 0 -> 1)."""

    def routes_with_second_variant(self, store):
        library = copy.deepcopy(fx.LIBRARY)
        row = next(raw for raw in library if raw["id"] == 321)
        row["actionLibraryList"].append({"id": 3215, "videoPath": "https://example.test/321b.mp4"})
        table = store.routes()
        table[("GET", "/api/app/actionLibraryGroup/list")] = fx.batch_route(library)
        return table

    def test_action_library_id_pins_the_variant(self):
        store = TemplateStore()
        app, _ = make_app(self, self.routes_with_second_variant(store))
        workouts.update_workout(app, "a" * 24, exercises=[
            {"name": "bent over row", "actionLibraryId": 3215, "sets": [{"reps": 8, "weight": 50}]}])
        self.assertEqual(store.posts[0]["actionLibraryList"][0]["actionLibraryId"], 3215)

    def test_without_action_library_id_the_first_variant_is_used(self):
        store = TemplateStore()
        app, _ = make_app(self, self.routes_with_second_variant(store))
        workouts.update_workout(app, "a" * 24, exercises=[
            {"name": "bent over row", "sets": [{"reps": 8, "weight": 50}]}])
        self.assertEqual(store.posts[0]["actionLibraryList"][0]["actionLibraryId"], 3210)

    def test_action_library_id_alone_resolves_the_group(self):
        store = TemplateStore()
        app, _ = make_app(self, store.routes())
        workouts.update_workout(app, "a" * 24, exercises=[
            {"actionLibraryId": 2940, "sets": [{"reps": 10, "weight": 20}]}])
        self.assertEqual(store.posts[0]["actionLibraryList"][0]["groupId"], 294)

    def test_get_workout_output_round_trips(self):
        store = TemplateStore()
        detail = copy.deepcopy(fx.TEMPLATE_9001)
        detail["actionLibraryList"][0]["actionLibraryId"] = 3215
        detail["actionLibraryList"][0]["selectCompletionMethod"] = "0,0"
        store.details[fx.TEMPLATES[0]["code"]] = detail
        app, _ = make_app(self, self.routes_with_second_variant(store))
        current = workouts.get_workout(app, "a" * 24)
        workouts.update_workout(app, "a" * 24, exercises=current["exercises"])
        sent = store.posts[0]["actionLibraryList"][0]
        self.assertEqual((sent["actionLibraryId"], sent["selectCompletionMethod"]), (3215, "0,0"))

    def test_mismatched_group_and_variant_writes_nothing(self):
        store = TemplateStore()
        app, fake = make_app(self, store.routes())
        with self.assertRaises(ToolError) as cm:
            workouts.update_workout(app, "a" * 24, exercises=[
                {"group_id": 416, "actionLibraryId": 3210, "sets": [{"reps": 8, "weight": 50}]}])
        self.assertIn("belongs to group_id 321", str(cm.exception))
        self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_unknown_variant_writes_nothing(self):
        store = TemplateStore()
        app, fake = make_app(self, store.routes())
        with self.assertRaises(ToolError):
            workouts.update_workout(app, "a" * 24, exercises=[
                {"actionLibraryId": 999999, "sets": [{"reps": 8, "weight": 50}]}])
        self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_bad_completion_method_writes_nothing(self):
        store = TemplateStore()
        app, fake = make_app(self, store.routes())
        for value in ("1,x", "-1", True):
            with self.subTest(value=value):
                with self.assertRaises(ToolError):
                    workouts.update_workout(app, "a" * 24, exercises=[
                        {"name": "bent over row", "selectCompletionMethod": value,
                         "sets": [{"reps": 8, "weight": 50}]}])
        self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])
