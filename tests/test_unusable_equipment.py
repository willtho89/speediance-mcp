"""Equipment owned but unusable.

Owning a bench you cannot lie on is not the same as not owning one: the movement looks
available in every list, so it has to be hidden explicitly rather than left to the
owned-equipment filter.
"""

from __future__ import annotations

import unittest
from dataclasses import replace

from mcp.server.mcpserver.exceptions import ToolError

from speediance_mcp.library import filter_exercises
from speediance_mcp.tools import exercises as exercise_tools
from tests import fixtures as fx
from tests.helpers import CREDS, make_app


def item(group_id, name, equipment):
    return {"groupId": group_id, "name": name, "category": "", "bodyParts": [], "muscles": [],
            "secondaryMuscles": [], "equipment": equipment, "equipmentIds": [], "unilateral": False,
            "kind": "reps", "recommendedWeightKg": None}


ITEMS = [item(1, "Flat Bench Press", ["Flat Bench", "Barbell"]),
         item(2, "Standing Row", ["Handles"]),
         item(3, "Incline Press", ["Incline Bench", "Barbell"])]


class TestFilter(unittest.TestCase):
    def test_barbell_catalog_alias_is_the_same_owned_and_unusable_gear(self):
        rows = filter_exercises(ITEMS, owned=["Flat Bench", "Barbell Bar"], owned_only=True)
        self.assertEqual([r["groupId"] for r in rows], [1])
        self.assertEqual([r["groupId"] for r in filter_exercises(ITEMS, unusable=["Barbell Bar"])], [2])

    def test_unusable_equipment_hides_a_movement_even_when_it_is_owned(self):
        rows = filter_exercises(ITEMS, owned=["Flat Bench", "Barbell", "Handles", "Incline Bench"],
                                owned_only=True, unusable=["Flat Bench"])
        self.assertEqual([r["name"] for r in rows], ["Incline Press", "Standing Row"])

    def test_it_hides_the_movement_without_owned_only_too(self):
        # The list is about what can be done, not about what was bought.
        rows = filter_exercises(ITEMS, unusable=["Flat Bench"])
        self.assertNotIn("Flat Bench Press", [r["name"] for r in rows])

    def test_matching_is_case_insensitive(self):
        rows = filter_exercises(ITEMS, unusable=["flat bench"])
        self.assertNotIn("Flat Bench Press", [r["name"] for r in rows])

    def test_an_empty_list_hides_nothing(self):
        self.assertEqual(len(filter_exercises(ITEMS, unusable=[])), 3)
        self.assertEqual(len(filter_exercises(ITEMS, unusable=None)), 3)


class TestPreference(unittest.TestCase):
    def localized_app(self, extra_gear=(), bench_equipment="1"):
        routes = fx.standard_routes()

        def accessories(request):
            language = request.headers["Accept-Language"]
            return [{"id": 1, "name": "Flachbank" if language == "de" else "Flat Bench"},
                    {"id": 5, "name": "Handles"}, *({"id": gid, "name": de if language == "de" else en}
                                                    for gid, en, de in extra_gear)]

        routes[("GET", "/api/app/accessories/list")] = accessories
        routes[("GET", "/api/app/actionLibraryGroup/list")] = [
            {"id": 321, "title": "Bankdrücken", "accessories": bench_equipment},
            {"id": 322, "title": "Stehender Zug", "accessories": "5"},
        ]
        app, fake = make_app(self, routes, creds=replace(CREDS, language="de"))
        return app, fake

    def test_localized_catalog_uses_stable_ids_for_saved_unusable_equipment(self):
        app, fake = self.localized_app()
        app.memory.set_preferences(owned_equipment=["Flat Bench", "Handles"], unusable_equipment=["Flat Bench"])
        rows = exercise_tools.list_exercises(app, owned_only=True)["exercises"]
        self.assertEqual([r["groupId"] for r in rows], [322])
        accessories = {r["name"]: r for r in exercise_tools.list_accessories(app)["accessories"]}
        self.assertFalse(accessories["Flachbank"]["usable"])
        self.assertTrue(accessories["Flachbank"]["owned"])
        self.assertEqual(app.memory.preferences()["unusable_equipment"], ["Flat Bench"])
        self.assertEqual([r.headers["Accept-Language"] for r in fake.calls("GET", "/api/app/accessories/list")],
                         ["de", "en"])

    def test_unmatched_exclusions_raise_instead_of_showing_unsuitable_gear(self):
        app, _ = self.localized_app()
        app.memory.set_preferences(unusable_equipment=["Banco plano"])
        for tool in (exercise_tools.list_exercises, exercise_tools.list_accessories):
            with self.subTest(tool=tool.__name__), self.assertRaisesRegex(ToolError, "Banco plano.*--language en"):
                tool(app)
        self.assertEqual(app.memory.preferences()["unusable_equipment"], ["Banco plano"])

    def test_return_to_english_fails_closed_for_unresolved_localized_exclusions(self):
        from speediance_mcp.config import save_credentials
        from speediance_mcp.tools.context import App
        from speediance_mcp.tools.memory_tools import set_preferences

        app, fake = self.localized_app()
        set_preferences(app, unusable_equipment=["Flachbank"])
        self.assertEqual(fake.requests, [])
        app.close()
        save_credentials(CREDS, app.home)
        restarted = App(app.home, transport=fake.transport(), min_interval=0)
        self.addCleanup(restarted.close)
        for tool in (exercise_tools.list_accessories, exercise_tools.list_exercises):
            with self.subTest(tool=tool.__name__), self.assertRaisesRegex(ToolError, "Flachbank.*set_preferences"):
                tool(restarted)
        self.assertEqual(restarted.memory.preferences()["unusable_equipment"], ["Flachbank"])

    def test_localized_duplicate_barbell_name_resolves_to_exercise_id(self):
        app, _ = self.localized_app([(4, "Barbell", "Langhantel"),
                                    (882629568921600, "Barbell Bar", "Langhantelstange")], "1,4")
        app.memory.set_preferences(unusable_equipment=["Langhantelstange"])
        rows = exercise_tools.list_exercises(app)["exercises"]
        self.assertEqual([r["groupId"] for r in rows], [322])
        catalog = {row["name"]: row for row in exercise_tools.list_accessories(app)["accessories"]}
        self.assertFalse(catalog["Langhantel"]["usable"])
        self.assertFalse(catalog["Langhantelstange"]["usable"])

    def test_it_round_trips_and_defaults_to_empty(self):
        app, _ = make_app(self)
        self.assertEqual(app.memory.preferences()["unusable_equipment"], [])
        app.memory.set_preferences(unusable_equipment=["Flat Bench", "  "])
        self.assertEqual(app.memory.preferences()["unusable_equipment"], ["Flat Bench"])

    def test_a_non_list_is_rejected_by_name(self):
        app, _ = make_app(self)
        with self.assertRaises(ValueError) as caught:
            app.memory.set_preferences(unusable_equipment="Flat Bench")
        self.assertIn("unusable_equipment", str(caught.exception))

    def test_list_accessories_flags_usable_separately_from_owned(self):
        app, _ = make_app(self)
        app.memory.set_preferences(owned_equipment=["Flat Bench"], unusable_equipment=["Flat Bench"])
        rows = exercise_tools.list_accessories(app)["accessories"]
        bench = next((r for r in rows if r["name"].lower() == "flat bench"), None)
        if bench is not None:            # only if the fixture catalog carries one
            self.assertTrue(bench["owned"])
            self.assertFalse(bench["usable"])
        self.assertTrue(all(r["usable"] for r in rows if r["name"].lower() != "flat bench"))


if __name__ == "__main__":
    unittest.main()
