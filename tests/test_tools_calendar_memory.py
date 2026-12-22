from __future__ import annotations

import json
import unittest

from mcp.server.mcpserver.exceptions import ToolError

from speediance_mcp.tools import calendar, memory_tools
from tests import fixtures as fx
from tests.helpers import make_app


class TestCalendarTools(unittest.TestCase):
    def test_book_and_remove_official_course_with_confirmation(self):
        code = "chest-code"
        date = "2026-09-11"
        path = "/api/app/courseReservation"
        saved = False

        def reserve(request):
            nonlocal saved
            saved = bool(json.loads(request.content)["status"])
            return True

        def month(_):
            return [{"date": date, "trainingPlanList": [
                {"courseId": 2577, "code": code, "title": "Chest", "isReservation": True,
                 "courseReservationId": 42}
            ] if saved else [{"courseId": 2577, "code": code, "isFinish": 1}]}]

        app, fake = make_app(self, {("GET", "/api/app/v2/course/page"): [
            {"id": 2577, "code": code, "courseTitle": "Chest"}],
            ("POST", path): reserve, ("GET", "/api/app/v5/trainingCalendar/monthNew"): month})
        self.assertEqual(calendar.schedule_workout(app, date, course_code=code), {
            "scheduled": True, "date": date, "courseCode": code, "name": "Chest", "verified": True})
        self.assertEqual(calendar.schedule_workout(app, date, add=False, course_code=code), {
            "unscheduled": True, "date": date, "courseCode": code, "name": "Chest", "verified": True})
        self.assertEqual([json.loads(r.content) for r in fake.calls("POST", path)], [
            {"status": status, "deviceType": 1, "thatDay": date, "courseCode": code} for status in (1, 0)])
        self.assertEqual(len(fake.calls("GET", "/api/app/v2/course/page")), 1)

    def test_invalid_or_ambiguous_booking_selector_never_contacts_speediance(self):
        app, fake = make_app(self, {})
        for tool in (calendar.schedule_workout, calendar.unschedule_workout):
            for args in ({}, {"code": "  "}, {"course_code": "  "},
                         {"code": "template", "course_code": "course"}):
                with self.subTest(tool=tool.__name__, args=args), self.assertRaisesRegex(ToolError, "exactly one"):
                    tool(app, "2026-09-11", **args)
        self.assertEqual(fake.requests, [])

    def test_course_booking_not_confirmed_if_calendar_disagrees(self):
        app, _ = make_app(self, {("GET", "/api/app/v2/course/page"): [{"id": 1, "code": "course"}],
                                 ("POST", "/api/app/courseReservation"): True,
                                 ("GET", "/api/app/v5/trainingCalendar/monthNew"): []})
        self.assertIs(calendar.schedule_workout(app, "2026-09-11", course_code="course")["verified"], False)

    def test_removal_is_not_verified_from_a_malformed_calendar(self):
        date = "2026-09-11"
        path = "/api/app/courseReservation"
        calendar_rows = iter([[{"date": date, "trainingPlanList": [
            {"courseReservationId": 42, "isReservation": True, "code": "course"}]}], {"unexpected": []}])
        app, fake = make_app(self, {("GET", "/api/app/v5/trainingCalendar/monthNew"): lambda _: next(calendar_rows),
                                    ("POST", path): True})
        with self.assertRaisesRegex(ToolError, "Check the Speediance app before retrying"):
            calendar.unschedule_workout(app, date, course_code="course")
        self.assertEqual(len(fake.calls("POST", path)), 1)

    def test_removal_is_not_confirmed_if_reservation_id_remains_without_code(self):
        date = "2026-09-11"
        old_row = {"courseReservationId": 42, "isReservation": True, "code": "course"}
        fresh_row = {"courseReservationId": "42", "isReservation": True}
        rows = iter([[{"date": date, "trainingPlanList": [row]}] for row in (old_row, fresh_row)])
        app, fake = make_app(self, {("GET", "/api/app/v5/trainingCalendar/monthNew"): lambda _: next(rows),
                                    ("POST", "/api/app/courseReservation"): True})
        self.assertFalse(calendar.unschedule_workout(app, date, course_code="course")["verified"])
        self.assertEqual(len(fake.calls("POST", "/api/app/courseReservation")), 1)

    def test_removal_is_not_confirmed_if_course_remains_without_reservation_id(self):
        date = "2026-09-11"
        old_row = {"courseReservationId": 42, "isReservation": True, "code": "course"}
        fresh_row = {"code": "course", "isReservation": True}
        rows = iter([[{"date": date, "trainingPlanList": [row]}] for row in (old_row, fresh_row)])
        app, fake = make_app(self, {("GET", "/api/app/v5/trainingCalendar/monthNew"): lambda _: next(rows),
                                    ("POST", "/api/app/courseReservation"): True})
        self.assertFalse(calendar.unschedule_workout(app, date, course_code="course")["verified"])
        self.assertEqual(len(fake.calls("POST", "/api/app/courseReservation")), 1)

    def test_removal_is_not_verified_from_calendar_day_without_date(self):
        date = "2026-09-11"
        old = [{"date": date, "trainingPlanList": [{"courseReservationId": 42, "isReservation": True, "code": "course"}]}]
        rows = iter([old, [{}]])
        app, fake = make_app(self, {("GET", "/api/app/v5/trainingCalendar/monthNew"): lambda _: next(rows),
                                    ("POST", "/api/app/courseReservation"): True})
        with self.assertRaisesRegex(ToolError, "Check the Speediance app before retrying"):
            calendar.unschedule_workout(app, date, course_code="course")
        self.assertEqual(len(fake.calls("POST", "/api/app/courseReservation")), 1)

    def test_schedule_and_unschedule(self):
        bookings = set()
        code = "a" * 24

        def reserve(request):
            body = json.loads(request.content)
            if body["status"]:
                bookings.add(body["thatDay"])
            else:
                bookings.discard(body["thatDay"])
            return True

        def month(_):
            return [{"date": date, "trainingPlanList": [
                {"type": 3, "templateId": 9001, "code": code, "isReservation": True, "isFinish": 0},
            ]} for date in sorted(bookings)]

        routes = fx.standard_routes()
        routes.update({("POST", fx.RESERVE_PATH): reserve,
                       ("GET", "/api/app/v5/trainingCalendar/monthNew"): month})
        app, fake = make_app(self, routes)
        got = calendar.schedule_workout(app, "2026-09-01", "a" * 24)
        self.assertEqual((got["scheduled"], got["name"]), (True, "Pull Day"))
        calendar.unschedule_workout(app, "2026-09-01", "a" * 24)
        self.assertTrue(calendar.schedule_workout(app, "2026-09-02", "a" * 24, add=False)["unscheduled"])
        bodies = [json.loads(r.content) for r in fake.calls("POST", fx.RESERVE_PATH)]
        self.assertEqual([b["status"] for b in bodies], [1, 0, 0])
        self.assertEqual(bodies[0]["thatDay"], "2026-09-01")

    def test_validation_writes_nothing(self):
        app, fake = make_app(self)
        with self.assertRaises(ToolError):
            calendar.schedule_workout(app, "2026-02-30", "a" * 24)
        with self.assertRaises(ToolError):
            calendar.schedule_workout(app, "2026-09-01", "unknown")
        self.assertEqual(fake.calls("POST", fx.RESERVE_PATH), [])

    def test_programs(self):
        app, _ = make_app(self)
        self.assertEqual(calendar.browse_programs(app, query="strength")["count"], 1)
        self.assertEqual(calendar.browse_programs(app, query="yoga")["count"], 0)
        detail = calendar.browse_programs(app, program_id=77)
        self.assertEqual(detail["program"]["name"], "Strength Foundations")
        self.assertEqual(detail["structure"]["weekList"], ["Week 1", "Week 2"])


class TestMemoryTools(unittest.TestCase):
    def test_round_trip(self):
        app, _ = make_app(self)
        memory_tools.set_preferences(app, goal="Strength", owned_equipment=["Barbell"], load_anchors={"321": 45})
        saved = memory_tools.remember_fact(app, "Knee pain on lunges", kind="constraint", category="injury",
                                           severity="soft", expires_days=14)
        got = memory_tools.get_preferences(app)
        self.assertEqual((got["goal"], got["owned_equipment"], got["load_anchors"]), ("Strength", ["Barbell"], {"321": 45.0}))
        soft = got["facts"]["constraints"]["soft"]
        self.assertEqual((soft[0]["text"], soft[0]["category"]), ("Knee pain on lunges", "injury"))
        forgotten = memory_tools.forget_fact(app, saved["fact"]["id"])
        self.assertEqual((forgotten["forgotten"], forgotten["fact"]["status"]), (True, "archived"))
        self.assertEqual(memory_tools.get_preferences(app)["facts"]["constraints"]["soft"], [])

    def test_avoided_exercises_carry_reason(self):
        app, _ = make_app(self)
        app.memory.mark_exercise(321, "preferred", "Barbell Bent Over Row")
        app.memory.mark_exercise(600, "avoided", "Single Arm Cable Row", reason="left shoulder")
        got = memory_tools.get_preferences(app)
        self.assertEqual(got["preferredExercises"], [{"groupId": 321, "name": "Barbell Bent Over Row"}])
        self.assertEqual(got["avoidedExercises"],
                         [{"groupId": 600, "name": "Single Arm Cable Row", "reason": "left shoulder"}])

    def test_load_anchors_merge_through_the_tool(self):
        app, _ = make_app(self)
        memory_tools.set_preferences(app, load_anchors={"321": 45})
        memory_tools.set_preferences(app, load_anchors={"500": 20})
        self.assertEqual(memory_tools.get_preferences(app)["load_anchors"], {"321": 45.0, "500": 20.0})
        memory_tools.set_preferences(app, load_anchors={"321": None})
        self.assertEqual(memory_tools.get_preferences(app)["load_anchors"], {"500": 20.0})

    def test_errors_are_tool_errors(self):
        app, _ = make_app(self)
        with self.assertRaises(ToolError):
            memory_tools.set_preferences(app, session_minutes=0)
        with self.assertRaises(ToolError):
            memory_tools.remember_fact(app, "  ", kind="observation", category="note")
        with self.assertRaises(ToolError):
            memory_tools.forget_fact(app, 404)
        with self.assertRaises(ToolError):
            memory_tools.forget_fact(app, "abc")
