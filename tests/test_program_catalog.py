"""Offline catalog pagination and official course reads."""

import asyncio
import json
import unittest
from typing import Any
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

from speediance_mcp.server import build_server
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
    def test_registered_courses_only_lists_all_device_courses_without_program_requests(self):
        rows = [{"id": i, "courseTitle": f"Workout {i}"} for i in range(1, 103)]
        rows[0] = {"id": 1}
        app, fake = make_app(self, {("GET", COURSES): pages(rows)})
        server = build_server(app, allowed_tools=["browse_programs"])

        def page(offset):
            result = asyncio.run(server.call_tool("browse_programs", {
                "courses_only": True, "limit": 100, "offset": offset,
            }))
            self.assertFalse(result.is_error)
            return json.loads(result.content[0].text)

        first = page(0)
        self.assertNotIn("programs", first)
        self.assertEqual((first["courseCount"], first["courseNextOffset"]), (102, 100))
        last = page(first["courseNextOffset"])
        self.assertIsNone(last["courseNextOffset"])
        self.assertEqual([c["courseId"] for c in first["courses"] + last["courses"]], list(range(1, 103)))
        filtered = browse_programs(app, query="workout 102", courses_only=True)
        self.assertEqual([c["courseId"] for c in filtered["courses"]], [102])
        self.assertEqual({(r.method, r.url.path) for r in fake.requests}, {("GET", COURSES)})

    def test_courses_only_reports_a_failed_feed_instead_of_an_empty_page(self):
        app, _ = make_app(self, {("GET", COURSES): {"unexpected": []}})
        with self.assertRaisesRegex(ToolError, "invalid"):
            browse_programs(app, courses_only=True)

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
                                         {"limit": 101}, {"limit": 2.5}, {"courses_only": 1},
                                         {"courses_only": True, "program_id": 77}]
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


class TestSchedule(unittest.TestCase):
    placeholders = (
        {}, {"courseTitle": ""}, {"courseTitle": " \t"}, {"code": ""}, {"code": "\n "},
        {"courseTitle": []}, {"courseTitle": 42}, {"code": {"label": "not a code"}}, {"code": 17},
        {"courseTitle": False}, {"code": True}, {"id": True}, {"id": 0},
        {"durationMinute": [15]}, {"durationMinute": True}, {"durationMinute": "unknown"},
        {"difficultyId": {"level": 2}}, {"difficultyId": False}, {"difficultyId": "unknown"},
    )

    def test_placeholder_only_schedule_warns_that_no_courses_were_returned(self):
        for placeholder in self.placeholders:
            with self.subTest(placeholder=placeholder):
                days = [{"day": 1, "courseList": [placeholder]}]
                program = {"id": 77, "exclusivePlanWeekList": [{"exclusivePlanDayList": days}]}
                app, _ = make_app(self, {("GET", PROGRAM): program})

                result = browse_programs(app, program_id=77)

                self.assertIn("no courses", result.get("scheduleWarning", ""))
                self.assertEqual(result["schedule"][0]["days"], [
                    {"day": 1, "courses": [], "emptyCourseList": True},
                ])

    def test_placeholder_only_day_in_partial_schedule_is_flagged(self):
        for placeholder in self.placeholders:
            with self.subTest(placeholder=placeholder):
                days = [{"day": 1, "courseList": [placeholder]}, {"day": 2, "courseList": [{"id": 12}]}]
                program = {"id": 77, "exclusivePlanWeekList": [{"exclusivePlanDayList": days}]}
                app, _ = make_app(self, {("GET", PROGRAM): program})

                result = browse_programs(app, program_id=77)

                self.assertIn("Some days have empty or unreadable course lists", result.get("scheduleWarning", ""))
                empty_day, valid_day = result["schedule"][0]["days"]
                self.assertEqual(empty_day, {"day": 1, "courses": [], "emptyCourseList": True})
                self.assertNotIn("emptyCourseList", valid_day)
                self.assertEqual([c["courseId"] for c in valid_day["courses"]], [12])

    def test_placeholders_with_readable_courses_do_not_warn(self):
        days = [{"day": 1, "courseList": [*self.placeholders, {"id": 12}, {"courseTitle": "Warmup"}]}]
        program = {"id": 77, "exclusivePlanWeekList": [{"exclusivePlanDayList": days}]}
        app, _ = make_app(self, {("GET", PROGRAM): program})

        result = browse_programs(app, program_id=77)

        self.assertNotIn("scheduleWarning", result)
        (day,) = result["schedule"][0]["days"]
        self.assertNotIn("emptyCourseList", day)
        self.assertEqual([(c["courseId"], c["title"]) for c in day["courses"]], [(12, None), (None, "Warmup")])

    def test_readable_partial_fields_each_keep_the_course(self):
        days = [{"day": 1, "courseList": [
            {"id": 12}, {"courseTitle": "Warmup"}, {"code": "c" * 24},
            {"durationMinute": 15}, {"durationMinute": 12.5}, {"difficultyId": 2},
        ]}, {"day": 2}]
        program = {"id": 77, "exclusivePlanWeekList": [{"exclusivePlanDayList": days}]}
        app, _ = make_app(self, {("GET", PROGRAM): program})

        result = browse_programs(app, program_id=77)

        self.assertNotIn("scheduleWarning", result)
        scheduled, omitted = result["schedule"][0]["days"]
        self.assertNotIn("emptyCourseList", scheduled)
        self.assertEqual(omitted, {"day": 2, "courses": []})
        self.assertEqual([
            {key: value for key, value in course.items() if value is not None}
            for course in scheduled["courses"]
        ], [
            {"courseId": 12}, {"title": "Warmup"}, {"courseCode": "c" * 24},
            {"minutes": 15}, {"minutes": 12.5}, {"difficulty": 2},
        ])

    def test_empty_training_days_are_distinct_from_omitted_lists(self):
        days = [{"day": 1, "courseList": []}, {"day": 2}, {"day": 3, "courseList": []}]
        program = {"id": 77, "deviceType": 1001, "exclusivePlanWeekList": [{"exclusivePlanDayList": days}]}
        app, fake = make_app(self, {("GET", PROGRAM): program, ("GET", PROGRAMS): [program]})
        self.assertEqual(browse_programs(app)["programs"][0]["deviceType"], 1001)
        result = browse_programs(app, program_id=77)
        self.assertIn("no courses", result["scheduleWarning"])
        self.assertEqual(result["schedule"][0]["days"], [
            {"day": 1, "courses": [], "emptyCourseList": True},
            {"day": 2, "courses": []},
            {"day": 3, "courses": [], "emptyCourseList": True},
        ])
        self.assertEqual([r.url.path for r in fake.requests], [PROGRAMS, PROGRAM])

    def test_partial_schedule_retains_courses_and_normal_schedule_has_no_warning(self):
        days = [{"day": 1, "courseList": [{"id": 12}]}, {"day": 2}]
        program = {"id": 77, "exclusivePlanWeekList": [{"exclusivePlanDayList": days}]}
        app, _ = make_app(self, {("GET", PROGRAM): program})
        self.assertNotIn("scheduleWarning", browse_programs(app, program_id=77))
        days.append({"day": 3, "courseList": []})
        result = browse_programs(app, program_id=77)
        self.assertIn("scheduleWarning", result)
        self.assertEqual(result["schedule"][0]["days"][0]["courses"][0]["courseId"], 12)
