"""Official course tool chain, offline and independent of booking and history."""

import asyncio
import json
import unittest
from dataclasses import replace

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from speediance_mcp.config import save_credentials
from speediance_mcp.server import build_server
from speediance_mcp.speediance.client import AuthExpired, Rejected
from speediance_mcp.tools import workouts
from speediance_mcp.tools.calendar import browse_programs
from tests.helpers import CREDS, api_error, make_app

PROGRAMS = "/api/mobile/exclusivePlan/page"
PROGRAM = "/api/app/exclusivePlan/77"
COURSE = "/api/app/v2/course/info/2577"
AI = "/api/app/aiCourse/info/2577"
GROUPS = "/api/app/actionLibraryGroup/list"
PLAN = {"id": 2577, "courseTitle": "Machine workout", "isAICourse": False,
        "actionLibraryList": [
            {"groupId": 52, "sort": 50, "title": "Row", "setsAndReps": "15,5,5",
             "weights": "33,47,47", "breakTime2": "50,90,90"},
            {"groupId": 20, "sort": 1, "title": "Stretch", "setsAndReps": "30,30",
             "weights": "0,0", "breakTime2": "0,5", "leftRight": "1,2"},
            {"groupId": 333, "title": "New movement", "setsAndReps": "10", "weights": "12"},
        ]}


class TestOfficialCourse(unittest.TestCase):
    def test_explicit_ai_type_reads_ai_and_preserves_incomplete_set_columns(self):
        action = {"groupId": 52, "setsAndReps": "5,5", "weights": "33", "breakTime2": "0"}
        app, fake = make_app(self, {("GET", AI): {**PLAN, "isAICourse": True, "actionLibraryList": [action]},
                                    ("GET", GROUPS): [{"id": 52, "completionMethod": 1}]})
        got = workouts.get_planned_session(app, 2577, type=4)
        self.assertEqual(got["planType"], "ai")
        self.assertEqual(got["exercises"][0]["sets"], [
            {"reps": 5, "weight": 33.0, "side": None, "rest": 0},
            {"reps": 5, "weight": None, "side": None, "rest": None}])
        self.assertEqual([(r.method, r.url.path) for r in fake.requests], [("GET", AI), ("GET", GROUPS)])

    def test_explicit_type_only_falls_back_on_confirmed_missing_resource_code(self):
        for kind, primary, secondary, plan in ((4, AI, COURSE, PLAN),
                                                 (1, COURSE, AI, {**PLAN, "isAICourse": True})):
            app, fake = make_app(self, {("GET", primary): api_error(100026, "Resource removed"),
                                        ("GET", secondary): plan, ("GET", GROUPS): []})
            got = workouts.get_planned_session(app, 2577, type=kind)
            self.assertEqual(got["planType"], "ai" if secondary == AI else "course")
            self.assertEqual([r.url.path for r in fake.requests], [primary, secondary, GROUPS])

    def test_explicit_ai_never_falls_back_on_invalid_payload_or_unrelated_errors(self):
        for response, error in (({**PLAN, "id": "2577"}, ToolError), ({**PLAN, "id": 999}, ToolError),
                                (PLAN, ToolError), (None, ToolError), (api_error(404, "Missing", 404), ToolError),
                                (api_error(403, "Forbidden", 403), Rejected),
                                (api_error(100026, "Forbidden", 403), Rejected),
                                (api_error(91, "Login expired"), AuthExpired)):
            with self.subTest(response=response):
                app, fake = make_app(self, {("GET", AI): response}, creds=replace(CREDS, password="synthetic-test"))
                with self.assertRaises(error):
                    workouts.get_planned_session(app, 2577, type=4)
                self.assertEqual([(r.method, r.url.path) for r in fake.requests], [("GET", AI)])

    def test_numeric_id_connects_the_registered_tools_without_calendar_or_history(self):
        code = "c" * 24
        program = {"id": 77, "weekList": [{"name": "Week 1"}], "exclusivePlanWeekList": [{
            "exclusivePlanDayList": [None, {"day": 1, "courseList": [None, {"id": 2577, "code": code}]},
                                     {"day": 2, "courseList": None}, {"day": 3, "courseList": "bad"}]
        }]}
        app, fake = make_app(self, {("GET", PROGRAM): program, ("GET", COURSE): PLAN,
                                    ("GET", GROUPS): [{"id": 52, "completionMethod": 1},
                                                      {"id": 20, "completionMethod": 2}]},
                             creds=replace(CREDS, unit="kg"))
        server = build_server(app)

        def call(name, arguments):
            result = asyncio.run(server.call_tool(name, arguments))
            assert isinstance(result, CallToolResult) and not result.is_error
            content = result.content[0]
            assert isinstance(content, TextContent)
            return json.loads(content.text)

        detail = call("browse_programs", {"program_id": 77})
        self.assertEqual(detail["structure"]["weekList"], ["Week 1"])
        first, rest, damaged = detail["schedule"][0]["days"]
        entry, = first["courses"]
        self.assertEqual((entry["courseCode"], entry["courseId"]), (code, 2577))
        self.assertEqual((rest["courses"], damaged["courses"]), ([], []))
        self.assertEqual([(r.method, r.url.path) for r in fake.requests], [("GET", PROGRAM)])
        plan = call("get_planned_session", {"course_id": entry["courseId"]})
        self.assertEqual((plan["courseId"], plan["planType"], plan["displayUnit"]), (2577, "course", "kg"))
        row, stretch, unknown = plan["exercises"]
        self.assertEqual([e["groupId"] for e in plan["exercises"]], [52, 20, 333])
        self.assertEqual(row["sets"][1], {"reps": 5, "weight": 47.0, "side": None, "rest": 90})
        self.assertEqual(stretch["sets"][0], {"seconds": 30, "weight": 0.0, "side": 1, "rest": 0})
        self.assertEqual(unknown["sets"][0], {"count": 10, "weight": 12.0, "side": None, "rest": None})
        self.assertEqual([(r.method, r.url.path) for r in fake.requests],
                         [("GET", PROGRAM), ("GET", COURSE), ("GET", GROUPS)])
        self.assertEqual(fake.requests[1].url.params["weightConfig"], "1")
        self.assertEqual(set(fake.requests[2].url.params.get_list("ids")), {"52", "20", "333"})
        self.assertEqual(list(app.api.cache_dir.glob("library-*")), [])

    def test_invalid_course_id_never_reaches_transport(self):
        app, fake = make_app(self, {})
        for value in (0, -1, True, 2.5, "c" * 24):
            with self.subTest(value=value), self.assertRaisesRegex(ToolError, "positive integer"):
                getattr(workouts, "get_planned_session")(app, value)
        self.assertEqual(fake.requests, [])

    def test_unavailable_course_never_falls_back_to_ai(self):
        for response in (None, {}, api_error(100026, "Resource removed"), api_error(404, "Missing", 404)):
            with self.subTest(response=response):
                app, fake = make_app(self, {("GET", COURSE): response})
                with self.assertRaisesRegex(ToolError, "browse_programs"):
                    getattr(workouts, "get_planned_session")(app, 2577)
                self.assertEqual([(r.method, r.url.path) for r in fake.requests], [("GET", COURSE)])

    def test_detail_errors_and_non_official_payload_are_not_hidden(self):
        for response, error in ((api_error(403, "Forbidden", 403), Rejected),
                                ({**PLAN, "isAICourse": True}, ToolError),
                                ({**PLAN, "id": 1376}, ToolError), ([PLAN], ToolError)):
            with self.subTest(response=response):
                app, fake = make_app(self, {("GET", COURSE): response})
                with self.assertRaises(error):
                    getattr(workouts, "get_planned_session")(app, 2577)
                self.assertEqual([(r.method, r.url.path) for r in fake.requests], [("GET", COURSE)])

    def test_malformed_csv_is_not_shifted_or_read_as_zero(self):
        action = {"title": "Unknown", "groupId": None, "setsAndReps": "inf,5,3.8,6",
                  "weights": "99,,NaN,17.5", "breakTime2": "99,0,99,bad", "leftRight": "1,2,1,1"}
        app, fake = make_app(self, {("GET", COURSE): {**PLAN, "actionLibraryList": [None, action]}})
        plan = getattr(workouts, "get_planned_session")(app, 2577)
        self.assertEqual(plan["exercises"][0]["sets"], [
            {"count": 5, "weight": None, "side": 2, "rest": 0},
            {"count": 6, "weight": 17.5, "side": 1, "rest": None},
        ])
        self.assertEqual(len(fake.requests), 1)

    def test_auth_failure_does_not_trigger_a_login_post_for_catalog_reads(self):
        creds = replace(CREDS, password="synthetic-test-password")
        for call, path in ((lambda app: browse_programs(app), PROGRAMS),
                           (lambda app: browse_programs(app, program_id=77), PROGRAM),
                           (lambda app: getattr(workouts, "get_planned_session")(app, 2577), COURSE)):
            app, fake = make_app(self, {("GET", path): api_error(91, "Login expired")}, creds=creds)
            with self.assertRaises(AuthExpired):
                call(app)
            self.assertEqual([(r.method, r.url.path) for r in fake.requests], [("GET", path)])

    def test_refreshed_credentials_can_be_reloaded_with_only_get_requests(self):
        fresh = replace(CREDS, token="new-test-token")

        def verify(request):
            return PLAN if request.headers["Token"] == fresh.token else api_error(91, "Login expired")

        app, fake = make_app(self, {("GET", COURSE): verify, ("GET", GROUPS): []})
        # Equivalent to a manual sign-in in another process after this app created its client.
        self.assertEqual(app.api.client.creds, CREDS)
        save_credentials(fresh, app.home)
        self.assertEqual(workouts.get_planned_session(app, 2577)["courseId"], 2577)
        self.assertEqual([(r.method, r.url.path) for r in fake.requests],
                         [("GET", COURSE), ("GET", COURSE), ("GET", GROUPS)])

    def test_group_lookup_is_batched_and_ambiguous_kind_remains_a_count(self):
        actions = [{"groupId": i, "setsAndReps": "30", "level": "3"} for i in range(1, 53)]
        actions.append(actions[0])
        metadata = [{"id": 1, "dataStatType": 0}, {"id": 52, "dataStatType": 6}]

        def groups(request):
            ids = {int(gid) for gid in request.url.params.get_list("ids")}
            return [row for row in metadata if row["id"] in ids]

        app, fake = make_app(self, {("GET", COURSE): {**PLAN, "actionLibraryList": actions},
                                    ("GET", GROUPS): groups})
        got = workouts.get_planned_session(app, 2577)["exercises"]
        self.assertEqual([len(r.url.params.get_list("ids")) for r in fake.calls("GET", GROUPS)], [50, 2])
        self.assertEqual(fake.requests[-1].url.params.get_list("ids"), ["51", "52"])
        self.assertEqual(len(got), 53)
        self.assertEqual(got[0]["sets"][0]["count"], 30)
        self.assertEqual(got[-2]["sets"][0]["seconds"], 30)
        self.assertEqual(got[-2]["sets"][0]["level"], 3)

    def test_group_lookup_auth_failure_does_not_post(self):
        creds = replace(CREDS, password="synthetic-test-password")
        app, fake = make_app(self, {("GET", COURSE): PLAN,
                                    ("GET", GROUPS): api_error(91, "Login expired")}, creds=creds)
        with self.assertRaises(AuthExpired):
            workouts.get_planned_session(app, 2577)
        self.assertEqual([(r.method, r.url.path) for r in fake.requests], [("GET", COURSE), ("GET", GROUPS)])
