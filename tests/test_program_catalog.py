"""Offline catalog pagination and official course reads."""

import unittest
from typing import Any
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

from speediance_mcp.tools.calendar import browse_programs
from tests.helpers import make_app

PROGRAMS = "/api/mobile/exclusivePlan/page"
COURSES = "/api/app/v2/course/page"
PROGRAM = "/api/app/exclusivePlan/77"
COURSE = "/api/app/v2/course/info/2577"


def pages(rows):
    def respond(request):
        page, size = (int(request.url.params[k]) for k in ("pageNo", "pageSize"))
        return rows[(page - 1) * size:page * size]
    return respond


class TestPagination(unittest.TestCase):
    def test_course_feed_failure_does_not_hide_existing_program_matches(self):
        app, _ = make_app(self, {("GET", PROGRAMS): [{"id": 77, "name": "Strength"}],
                                 ("GET", COURSES): {"unexpected": []}})
        result = browse_programs(app, "strength")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["programs"][0]["id"], 77)
        self.assertIn("courseSearchError", result)
        self.assertNotIn("courseCount", result)

    def test_programs_continue_past_both_previous_caps(self):
        app, fake = make_app(self, {("GET", PROGRAMS): pages([
            {"id": i, "name": f"Program {i}"} for i in range(1, 212)
        ])})
        first = browse_programs(app)
        self.assertEqual(len(first["programs"]), 50)
        self.assertEqual(first["count"], 211)
        self.assertEqual(first["nextOffset"], 50)
        self.assertNotIn("courses", first)
        later = browse_programs(app, offset=200, limit=10)
        self.assertEqual([row["id"] for row in later["programs"]], list(range(201, 211)))
        self.assertEqual(later["nextOffset"], 210)
        last = browse_programs(app, offset=later["nextOffset"], limit=10)
        self.assertEqual([row["id"] for row in last["programs"]], [211])
        self.assertIsNone(last["nextOffset"])
        self.assertEqual({(r.method, r.url.path) for r in fake.requests}, {("GET", PROGRAMS)})

    def test_filtered_courses_and_programs_have_independent_continuations(self):
        courses: list[dict | None] = [{"id": i, "code": f"{i:024x}", "courseTitle": "Machine workout",
                    "categoryList": [None, {"categoryName": "Strength"}]} for i in range(1, 116)]
        courses[0] = {"id": 990, "code": "c" * 24, "courseTitle": "Strength warmup"}
        courses[1] = None
        app, fake = make_app(self, {("GET", PROGRAMS): [{"id": 77, "description": "strength"}],
                                    ("GET", COURSES): pages(courses)})
        first = browse_programs(app, " Strength ")
        self.assertEqual(first["count"], 1)
        self.assertIsNone(first["nextOffset"])
        self.assertEqual(first["courseCount"], 114)
        self.assertEqual(first["courses"][0]["courseId"], 990)
        self.assertEqual(first["courses"][1]["categories"], ["Strength"])
        self.assertEqual(first["courseNextOffset"], 50)
        next_page = browse_programs(app, "strength", offset=first["courseNextOffset"], limit=50)
        self.assertEqual(next_page["programs"], [])
        self.assertEqual(next_page["courses"][0]["courseId"], 52)
        ids = [row["courseId"] for p in (first, next_page) for row in p["courses"]]
        self.assertEqual(len(ids), len(set(ids)))
        last = browse_programs(app, "strength", offset=next_page["courseNextOffset"])
        self.assertEqual(last["courses"][-1]["courseId"], 115)
        self.assertIsNone(last["courseNextOffset"])
        self.assertTrue(all(r.url.params["deviceTypes"] == "1" for r in fake.calls("GET", COURSES)))
        self.assertEqual({(r.method, r.url.path) for r in fake.requests},
                         {("GET", PROGRAMS), ("GET", COURSES)})

    def test_empty_and_out_of_range(self):
        app, _ = make_app(self, {("GET", PROGRAMS): [{"id": 77, "name": "Base"}],
                                 ("GET", COURSES): []})
        self.assertEqual(browse_programs(app, offset=1)["programs"], [])
        empty = browse_programs(app, "no match")
        self.assertEqual((empty["count"], empty["courseCount"]), (0, 0))
        self.assertEqual((empty["programs"], empty["courses"]), ([], []))
        self.assertIsNone(empty["nextOffset"])
        self.assertIsNone(empty["courseNextOffset"])

    def test_bad_arguments_are_rejected_before_fetching(self):
        app, fake = make_app(self, {})
        invalid: list[dict[str, Any]] = [{"offset": -1}, {"offset": True}, {"limit": 0},
                                         {"limit": 101}, {"limit": 2.5}]
        for args in invalid:
            with self.subTest(args=args), self.assertRaises(ToolError):
                browse_programs(app, **args)
        self.assertEqual(fake.requests, [])

    def test_repeated_full_page_is_reported(self):
        app, fake = make_app(self, {("GET", PROGRAMS): lambda r: [
            {"id": i + 1} for i in range(int(r.url.params["pageSize"]))
        ]})
        with self.assertRaisesRegex(ToolError, "repeated"):
            browse_programs(app)
        self.assertEqual(len(fake.requests), 2)

    def test_partial_overlap_is_not_counted_as_an_extra_match(self):
        rows = [{"id": i} for i in range(1, 202)]
        rows[-1]["id"] = rows[-2]["id"]
        app, fake = make_app(self, {("GET", PROGRAMS): pages(rows)})
        with self.assertRaisesRegex(ToolError, "repeated"):
            browse_programs(app)
        self.assertEqual(len(fake.requests), 2)

    def test_runaway_catalog_scan_has_an_explicit_error(self):
        app, fake = make_app(self, {("GET", PROGRAMS): pages([{"id": i + 1} for i in range(700)])})
        with patch("speediance_mcp.speediance.api.CATALOG_MAX_PAGES", 2):
            with self.assertRaisesRegex(ToolError, "page limit"):
                browse_programs(app)
        self.assertEqual(len(fake.requests), 2)

    def test_invalid_page_is_not_mistaken_for_empty_results(self):
        app, _ = make_app(self, {("GET", PROGRAMS): {"unexpected": []}})
        with self.assertRaisesRegex(ToolError, "invalid"):
            browse_programs(app)

    def test_exact_stable_code_returns_a_fresh_numeric_id(self):
        code = "c" * 24
        data = [{"id": 1376, "code": code, "courseTitle": "Machine workout"}]
        app, fake = make_app(self, {("GET", PROGRAMS): [], ("GET", COURSES): lambda _: data})
        self.assertEqual(browse_programs(app, code)["courses"][0]["courseId"], 1376)
        data[0]["id"] = 2577
        self.assertEqual(browse_programs(app, code)["courses"][0]["courseId"], 2577)
        self.assertEqual(browse_programs(app, code[:-1])["courses"], [])
        self.assertEqual(len(fake.calls("GET", COURSES)), 3)

    def test_code_only_row_does_not_duplicate_a_course_with_a_current_id(self):
        code = "c" * 24
        current = {"id": 2577, "code": code, "courseTitle": "Machine workout"}
        malformed = {"code": code, "courseTitle": "Machine workout"}
        filler = [{"id": i, "code": f"{i:024x}", "courseTitle": "Other"} for i in range(1, 100)]
        for first, last in ((malformed, current), (current, malformed)):
            with self.subTest(first=first):
                app, _ = make_app(self, {("GET", PROGRAMS): [], ("GET", COURSES): pages([first, *filler, last])})
                found = browse_programs(app, code)
                self.assertEqual(found["courseCount"], 1)
                self.assertEqual(found["courses"][0]["courseId"], 2577)
