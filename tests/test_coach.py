"""Training mode tests use only the synthetic account and injected API transport."""
from __future__ import annotations

import asyncio
import json
import sys
import unittest
from dataclasses import replace
from datetime import date
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

from speediance_mcp.coach import followup, tools, watch
from speediance_mcp.coach.server import endpoint, serve, training_server
from speediance_mcp.coach.settings import Jobs
from speediance_mcp.speediance.client import AuthExpired
from speediance_mcp.tools.context import App
from tests import fixtures as fx
from tests.helpers import CREDS, api_error, make_app
from tests.test_client import BYPASS, PROFILE, VERIFY
from tests.test_template_identity import DATE, MONTH_PATH
from tests.test_tools_workouts import PUSH, TemplateStore


def setup(test, routes=None, creds=CREDS):
    app, fake = make_app(test, routes, creds=creds)
    app.coach = True
    return app, fake


class TestCoach(unittest.TestCase):
    def test_only_training_actions(self):
        app, _ = setup(self)
        server = training_server(app)
        available = asyncio.run(server.list_tools())
        self.assertEqual(len(available), 26)
        self.assertEqual({t.name for t in available if not t.annotations.read_only_hint}, {
            "create_workout", "update_workout", "schedule_workout", "unschedule_workout",
            "log_off_machine_workout", "mark_exercise", "set_preferences", "remember_fact",
        })
        self.assertFalse(any(t.name.startswith(("delete", "login", "followup")) for t in available))
        self.assertEqual(set(tools.check_connection(app)), {"connected", "region", "displayUnit"})
        detail = tools.get_session_detail(app, 5001)
        self.assertNotIn("maxHeartRate", detail["exercises"][0]["setLog"][0])
        self.assertNotIn("otherActivities", str(tools.get_calendar(app, "2026-08")))

    def test_tls_required_and_no_proxy_headers(self):
        import ssl
        app, _ = setup(self)
        for bad in ("http://example.org", "https://u@example.org", "https://example.org/mcp", "https://*"):
            with self.assertRaises(ValueError):
                endpoint(app, bad)
        key = app.home / "server.key"
        key.touch(mode=0o600)
        with patch("speediance_mcp.coach.server.App", return_value=app), patch("speediance_mcp.coach.server.uvicorn.run") as run:
            self.assertEqual(serve("https://example.org", app.home, "127.0.0.1", 8765, None), 0)
            self.assertEqual(run.call_args.kwargs["ssl_cert_reqs"], ssl.CERT_REQUIRED)
            self.assertFalse(run.call_args.kwargs["proxy_headers"])

    def test_get_renews_once_and_other_client_reuses_disk_session(self):
        routes = {("GET", PROFILE): lambda req: fx.PROFILE if req.headers["Token"] == "new" else api_error(91, "expired"),
                  ("POST", VERIFY): {}, ("POST", BYPASS): {"token": "new", "appUserId": 1001}}
        app, fake = setup(self, routes, replace(CREDS, password="synthetic"))
        other = App(home=app.home, coach=True, transport=fake.transport(), min_interval=0)
        self.addCleanup(other.close)
        stale = other.api
        self.assertTrue(tools.check_connection(app)["connected"])
        self.assertEqual(stale.profile(), fx.PROFILE)
        self.assertEqual(len(fake.calls("POST", BYPASS)), 1)
        self.assertEqual(len(fake.calls("GET", PROFILE)), 4)

    def test_only_get_and_bike_can_renew(self):
        for method, client in [("POST", "bike"), ("DELETE", "bike"), ("GET", "phone")]:
            routes = {(method, PROFILE): api_error(91, "expired")}
            app, fake = setup(self, routes, replace(CREDS, password="synthetic", client_type=client))
            with self.assertRaises(AuthExpired):
                app.api.client.request(method, PROFILE)
            self.assertEqual(len(fake.requests), 1)

    def test_preflight_refresh_then_create_and_edit_through_mcp(self):
        store = TemplateStore()
        routes = store.routes()
        routes.update({("GET", PROFILE): lambda req: fx.PROFILE if req.headers["Token"] == "new" else api_error(91, "expired"),
                       ("POST", VERIFY): {}, ("POST", BYPASS): {"token": "new", "appUserId": 1001}})
        app, fake = setup(self, routes, replace(CREDS, password="synthetic"))
        server = training_server(app)
        def call(tool, **args):
            result = asyncio.run(server.call_tool(tool, args))
            return result.structured_content or json.loads(result.content[0].text)
        created = call("create_workout", name="Sample", exercises=PUSH)
        self.assertTrue(created["verified"])
        edited = call("update_workout", template_id=created["code"], name="Edited")
        self.assertTrue(edited["verified"])
        self.assertEqual([body["name"] for body in store.posts], ["Sample", "Edited"])
        self.assertEqual(len(fake.calls("POST", BYPASS)), 1)

    def test_calendar_requires_explicit_day_and_exact_pair(self):
        item = {"templateId": 9001, "code": "a" * 24, "isReservation": True}
        for plans in (None, [item, item], [dict(item, templateId=None)], [dict(item, isReservation=1.0)],
                      [dict(item, templateId=43)], [dict(item, code="wrong")]):
            app, fake = setup(self)
            fake.routes["GET", MONTH_PATH] = [] if plans is None else [{"date": DATE, "trainingPlanList": plans}]
            fake.routes["POST", fx.RESERVE_PATH] = True
            with self.assertRaises(ToolError):
                (tools.schedule_workout if plans else tools.unschedule_workout)(app, DATE, item["code"])
            self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), 1)
        app, fake = setup(self)
        fake.routes["POST", fx.RESERVE_PATH] = True
        for action, plans in ((tools.schedule_workout, [item]), (tools.unschedule_workout, [])):
            fake.routes["GET", MONTH_PATH] = [{"date": DATE, "trainingPlanList": plans}]
            self.assertTrue(action(app, DATE, item["code"])["verified"])

    def test_alias_collision_stops_before_booking(self):
        app, fake = setup(self)
        fake.routes["GET", fx.TEMPLATES_PATH] = [*fx.TEMPLATES, {"id": 9, "code": "9001"}]
        with self.assertRaises(ToolError):
            tools.schedule_workout(app, DATE, "a" * 24)
        self.assertFalse(fake.calls("POST", fx.RESERVE_PATH))

    def test_comparison_rejects_skips_and_duplicate_movements(self):
        item = {"groupId": 10, "kind": "reps", "name": "Example", "setLog": [{"weight": 20, "reps": 12}] * 2}
        self.assertIn(10, watch.comparable({"exercises": [item]}))
        for exercises in ([item, item], [dict(item, skippedSets=1)]):
            self.assertFalse(watch.comparable({"exercises": exercises}))


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux-only scheduler interface")
class TestJobs(unittest.TestCase):
    def settings(self, home):
        return Jobs(sockets=home, state=home, timezone="UTC", schedule={0: "Pull Day", 1: "Example"})

    def test_fixed_requests(self):
        from speediance_mcp.coach.sockets import arguments
        today = date(2026, 9, 1)
        self.assertEqual(arguments("status", b"2026-09-01\n", today), [DATE])
        self.assertEqual(arguments("watch", b"1\n", today), [])
        for role, data in (("followup", b"2\n"), ("status", b"2026-08-01\n"), ("watch", b"1\n1\n")):
            with self.assertRaises(ValueError):
                arguments(role, data, today)

    def test_restart_after_interrupted_write(self):
        from speediance_mcp.coach.jobs import run, save
        app, fake = setup(self)
        path = app.home / "followup.json"
        save(path, {"day": DATE, "status": "booking"})
        self.assertIn("Interrupted", run(app, self.settings(app.home), "followup"))
        self.assertEqual(json.loads(path.read_bytes())["status"], "review")
        self.assertFalse([r for r in fake.requests if r.method != "GET"])

    def test_one_attempt_on_expired_booking(self):
        app, fake = setup(self, creds=replace(CREDS, password="synthetic"))
        settings = self.settings(app.home)
        fake.routes["GET", fx.HISTORY_PATH] = [dict(fx.HISTORY[0], startTime="2026-08-31T11:00",
                                                    endTime="2026-08-31T12:00")]
        fake.routes["GET", MONTH_PATH] = lambda req: [{"date": req.url.params["date"] + (
            "-31" if req.url.params["date"] == "2026-08" else "-01"), "trainingPlanList": []}]
        fake.routes["GET", fx.TEMPLATES_PATH] = [dict(fx.TEMPLATES[0], name="Example")]
        fake.routes["POST", fx.RESERVE_PATH] = api_error(91, "expired")
        saved = []
        def attempt(state):
            return followup.run(app, fx.TODAY, settings, state, lambda s: saved.append(s.copy()))
        self.assertIn("unconfirmed", attempt({}))
        self.assertEqual([s["status"] for s in saved], ["booking", "review"])
        self.assertEqual(attempt(saved[-1]), "")
        self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), 1)
        self.assertFalse(fake.calls("POST", BYPASS))

    def test_copy_only_from_matching_source_with_original_variant(self):
        from speediance_mcp.coach.settings import Derive
        store = TemplateStore()
        store.details["a" * 24]["actionLibraryList"][0].update(sportMode="1,1", selectCompletionMethod="1,1")
        app, _ = setup(self, store.routes())
        settings = self.settings(app.home)
        settings.derive = Derive(source=0, target=1, unit="lb", expected=[(321, 2)], desired=[(321, 3)])
        plan = followup.derive_plan(app, settings, store.rows)
        self.assertEqual(plan[0]["actionLibraryId"], 3210)
        self.assertEqual([s["weight"] for s in plan[0]["sets"]], [30, 40, 40])
        settings.derive.expected = [(321, 1)]
        self.assertIsNone(followup.derive_plan(app, settings, store.rows))
        self.assertFalse(store.posts)
