"""Training mode tests use only the synthetic account and injected API transport."""
from __future__ import annotations

import asyncio
import json
import sys
import unittest
from dataclasses import replace
from datetime import date, datetime, time
from unittest.mock import patch

import httpx2
from mcp.server.mcpserver.exceptions import ToolError

from speediance_mcp.coach import followup, tools, watch
from speediance_mcp.coach.server import endpoint, serve, training_server
from speediance_mcp.coach.settings import Jobs
from speediance_mcp.speediance.client import AuthExpired, SpeedianceError
from speediance_mcp.tools.context import App
from tests import fixtures as fx
from tests.helpers import CREDS, api_error, make_app
from tests.test_client import BYPASS, PROFILE, VERIFY
from tests.test_template_identity import DATE, MONTH_PATH
from tests.test_tools_workouts import PUSH, TemplateStore


def noon(day):
    return datetime.combine(day, time(12))


def calendar_route(days):
    return lambda req: [row for row in days if row["date"][:7] == req.url.params["date"]]


def setup(test, routes=None, creds=CREDS):
    app, fake = make_app(test, routes, creds=creds)
    app.coach = True
    return app, fake


class TestCoach(unittest.TestCase):
    def test_only_training_actions(self):
        app, fake = setup(self)
        server = training_server(app)
        available = asyncio.run(server.list_tools())
        self.assertEqual(len(available), 26)
        self.assertEqual({t.name for t in available if not t.annotations.read_only_hint}, {
            "create_workout", "update_workout", "schedule_workout", "unschedule_workout",
            "log_off_machine_workout", "mark_exercise", "set_preferences", "remember_fact",
        })
        self.assertEqual({t.name for t in available if t.annotations.destructive_hint}, {
            "update_workout", "unschedule_workout", "mark_exercise", "set_preferences", "remember_fact",
        })
        self.assertFalse(any(t.name.startswith(("delete", "login", "followup")) for t in available))
        self.assertEqual(set(tools.check_connection(app)), {"connected", "region", "displayUnit"})
        detail = tools.get_session_detail(app, 5001)
        self.assertNotIn("maxHeartRate", detail["exercises"][0]["setLog"][0])
        fake.routes["GET", MONTH_PATH] = calendar_route(fx.CALENDAR_2026_08)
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

    def test_rename_checks_count_in_detail_even_without_inventory_count(self):
        from speediance_mcp.tools import workouts

        for count in (2, "2", 1, "1"):
            with self.subTest(count=count):
                store = TemplateStore()
                store.rows[0].pop("actionNum")
                store.details["a" * 24]["actionNum"] = count
                app, fake = setup(self, store.routes())
                if int(count) == 1:
                    self.assertTrue(workouts.update_workout(app, "a" * 24, name="Edited")["verified"])
                    self.assertEqual(len(store.posts), 1)
                else:
                    with self.assertRaisesRegex(ToolError, "exercise count"):
                        workouts.update_workout(app, "a" * 24, name="Edited")
                    self.assertFalse(fake.calls("POST", fx.SAVE_TEMPLATE_PATH))

    def test_rename_does_not_replace_an_intervening_edit(self):
        from speediance_mcp.tools import workouts

        store = TemplateStore()
        app, fake = setup(self, store.routes())
        def detail(req):
            result = store.details["a" * 24]
            if len(fake.calls("GET", fx.TEMPLATE_DETAIL_PATH)) == 2:
                result["actionLibraryList"][0]["weights"] = "33,35"
            return result
        fake.routes["GET", fx.TEMPLATE_DETAIL_PATH] = detail
        with self.assertRaisesRegex(ToolError, "changed before saving"):
            workouts.update_workout(app, "a" * 24, name="Edited")
        self.assertFalse(store.posts)

    def test_calendar_requires_explicit_day_and_exact_pair(self):
        item = {"templateId": 9001, "code": "a" * 24, "isReservation": True}
        for plans in (None, [item, item], [dict(item, templateId=None)], [dict(item, isReservation=1.0)],
                      [dict(item, templateId=43)], [dict(item, code="wrong")], [dict(item, isFinish="1")],
                      [dict(item, type=1)], [dict(item, courseId=41)], [dict(item, courseReservationId=99)]):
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

    def test_course_bookings_count_for_day_flag_without_matching_a_template(self):
        template = {"templateId": 9001, "code": "a" * 24, "isReservation": True}
        for course in ({"type": 4, "courseId": 2577}, {"type": 1, "courseId": 2577, "templateId": 0},
                       {"type": 2, "courseId": 2577, "templateId": "0", "code": "official"}):
            for add in (True, False):
                with self.subTest(course=course, add=add):
                    app, fake = setup(self)
                    plans = [dict(course, isReservation=True)] + ([template] if add else [])
                    fake.routes["GET", MONTH_PATH] = [{"date": DATE, "isReservationDay": True,
                                                        "trainingPlanList": plans}]
                    fake.routes["POST", fx.RESERVE_PATH] = True
                    action = tools.schedule_workout if add else tools.unschedule_workout
                    self.assertTrue(action(app, DATE, template["code"])["verified"])
                    self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), 1)

    def test_ambiguous_month_cannot_confirm_removal(self):
        for alias in (DATE, "20260901", "2026-W36-2", "2026-08-31", None):
            with self.subTest(alias=alias):
                app, fake = setup(self)
                item = {"templateId": 9001, "code": "a" * 24, "isReservation": True}
                fake.routes["GET", MONTH_PATH] = [
                    {"date": DATE, "trainingPlanList": []}, {"date": alias, "trainingPlanList": [item]},
                ]
                fake.routes["POST", fx.RESERVE_PATH] = True
                with self.assertRaisesRegex(ToolError, "could not confirm"):
                    tools.unschedule_workout(app, DATE, item["code"])
                self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), 1)

    def test_missing_template_after_reservation_warns_against_retry(self):
        for action in (tools.schedule_workout, tools.unschedule_workout):
            app, fake = setup(self)
            inventories = iter([fx.TEMPLATES, []])
            fake.routes["GET", fx.TEMPLATES_PATH] = lambda req, rows=inventories: next(rows)
            fake.routes["POST", fx.RESERVE_PATH] = True
            with self.assertRaisesRegex(ToolError, "could not confirm.*Check the Speediance app before retrying"):
                action(app, DATE, "a" * 24)
            self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), 1)

    def test_day_and_entry_reservations_must_agree(self):
        item = {"templateId": 9001, "code": "a" * 24, "isReservation": True}
        for action, flag, plans in ((tools.unschedule_workout, True, []),
                                    (tools.unschedule_workout, "true", [dict(item, isReservation=False)]),
                                    (tools.schedule_workout, False, [item])):
            app, fake = setup(self)
            fake.routes["GET", MONTH_PATH] = [{"date": DATE, "isReservationDay": flag, "trainingPlanList": plans}]
            fake.routes["POST", fx.RESERVE_PATH] = True
            with self.assertRaisesRegex(ToolError, "could not confirm"):
                action(app, DATE, item["code"])
            self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), 1)

    def test_alias_collision_stops_before_booking(self):
        app, fake = setup(self)
        fake.routes["GET", fx.TEMPLATES_PATH] = [*fx.TEMPLATES, {"id": 9, "code": "9001"}]
        with self.assertRaises(ToolError):
            tools.schedule_workout(app, DATE, "a" * 24)
        self.assertFalse(fake.calls("POST", fx.RESERVE_PATH))

    def test_http_calendar_excludes_future_completions_and_uses_local_month(self):
        app, fake = setup(self)
        fake.routes["GET", MONTH_PATH] = []
        fake.routes["GET", fx.HISTORY_PATH] = fx.history_route([
            dict(fx.HISTORY[0], startTime="2026-08-31T22:15-04:00", endTime="2026-08-31T22:50-04:00"),
            dict(fx.HISTORY[1], startTime="2026-09-02T18:00", endTime="2026-09-02T19:00"),
        ])
        with patch("speediance_mcp.coach.tools.datetime") as clock, patch(
            "speediance_mcp.coach.tools.ZoneInfo", side_effect=AssertionError("UTC needs no IANA database")
        ):
            clock.now.return_value = datetime.fromisoformat("2026-09-01T12:00Z")
            self.assertFalse(tools.get_calendar(app, "2026-08")["days"])
            day, = tools.get_calendar(app, "2026-09")["days"]
            self.assertEqual(day["date"], "2026-09-01")
            self.assertEqual([p["trainingId"] for p in day["trainingPlanList"]], [5000])

    def test_reserved_courses_ai_and_templates_open_with_the_right_tool(self):
        from tests.test_planned_course import AI, COURSE, GROUPS, PLAN

        app, fake = setup(self)
        fake.routes["GET", COURSE] = PLAN
        fake.routes["GET", AI] = dict(PLAN, isAICourse=True)
        fake.routes["GET", GROUPS] = []
        code = "a" * 24
        bookings = [{"courseId": 2577, "type": t} for t in (1, 2, 4)]
        bookings.extend([{"templateId": 9001, "type": 3, "code": code},
                         {"templateId": 43, "type": 3, "code": code},
                         {"templateId": 9001, "type": 3, "code": "b" * 24},
                         {"courseId": True, "type": 1}, {"courseId": 2577, "type": 4, "templateId": 12},
                         {"courseId": 2577}, {"courseId": 2577, "type": 4, "isFinish": 1}])
        fake.routes["GET", MONTH_PATH] = [{"date": DATE, "trainingPlanList": [
            dict(b, isReservation=True, privateField="hidden") for b in bookings]}]
        server = training_server(app)
        description = next(t.description for t in asyncio.run(server.list_tools()) if t.name == "get_planned_session")
        self.assertIn("get_planned_workouts", description)
        def call(name, args):
            result = asyncio.run(server.call_tool(name, args))
            return result.structured_content or json.loads(result.content[0].text)
        items = call("get_planned_workouts", {"month": DATE[:7]})["workouts"]
        self.assertNotIn("hidden", str(items))
        self.assertEqual(len(fake.calls("GET", fx.TEMPLATES_PATH)), 1)
        for item, kind in zip(items[:3], (1, 2, 4), strict=True):
            opened = item["openWith"].copy()
            name = opened.pop("tool")
            self.assertEqual(opened, {"course_id": 2577, "type": kind})
            self.assertEqual(call(name, opened)["planType"], "ai" if kind == 4 else "course")
        self.assertEqual(items[3]["openWith"], {"tool": "get_workout", "code": code})
        self.assertEqual(call("get_workout", {"code": code})["id"], 9001)
        self.assertFalse(any("openWith" in item for item in items[4:]))
        self.assertTrue(all(r.method == "GET" for r in fake.requests))

    def test_comparison_rejects_skips_and_duplicate_movements(self):
        item = {"groupId": 10, "kind": "reps", "name": "Example", "setLog": [{"weight": 20, "reps": 12}] * 2}
        self.assertIn(10, watch.comparable({"exercises": [item]}))
        for exercises in ([item, item], [dict(item, skippedSets=1)]):
            self.assertFalse(watch.comparable({"exercises": exercises}))


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux-only scheduler interface")
class TestJobs(unittest.TestCase):
    def settings(self, home):
        return Jobs(sockets=home, state=home, timezone="UTC", schedule={0: "Pull Day", 1: "Example"})

    def followup_fixture(self, *, derive=False, days=()):
        from speediance_mcp.coach.settings import Derive

        store = TemplateStore()
        store.details["a" * 24]["actionLibraryList"][0].update(sportMode="1,1", selectCompletionMethod="1,1")
        app, fake = setup(self, store.routes())
        settings = self.settings(app.home)
        today = date(2026, 9, 1)
        history = [dict(fx.HISTORY[0], startTime="2026-08-31T11:00", endTime="2026-08-31T12:00")]
        fake.routes["GET", fx.HISTORY_PATH] = lambda req: history
        calendar = {"2026-08-31": [], "2026-09-01": [], "2026-09-07": [], "2026-09-08": []}
        calendar.update({day: [] for day in days})
        fake.routes["GET", MONTH_PATH] = lambda req: [
            {"date": day, "trainingPlanList": plans}
            for day, plans in calendar.items() if day.startswith(req.url.params["date"])
        ]
        if derive:
            settings.derive = Derive(source=0, target=1, unit="lb", aliases=["Legacy Example"],
                                     expected=[(321, 2)], desired=[(321, 3)])
        else:
            store.rows.append({"id": 9100, "code": "b" * 24, "name": "Example"})

        def reserve(req):
            row = next(r for r in store.rows if r["name"] == "Example")
            day = json.loads(req.content)["thatDay"]
            calendar[day] = [{"templateId": row["id"], "code": row["code"], "isReservation": True}]
            return True

        fake.routes["POST", fx.RESERVE_PATH] = reserve
        return app, fake, settings, today, history, store

    def assert_no_posts(self, fake):
        self.assertEqual([r.url.path for r in fake.requests if r.method == "POST"], [])

    def test_status_uses_local_day_with_empty_calendar_at_month_boundary(self):
        from speediance_mcp.coach import jobs

        app, fake = setup(self)
        settings = self.settings(app.home)
        settings.timezone = "Europe/Berlin"
        fake.routes["GET", MONTH_PATH] = []
        fake.routes["GET", fx.HISTORY_PATH] = fx.history_route([
            dict(fx.HISTORY[0], startTime="2026-08-31T22:15:00+00:00", endTime="2026-08-31T23:00:00+00:00"),
        ])
        for day, expected in (("2026-08-31", "no"), ("2026-09-01", "yes"), ("2026-09-02", "no")):
            with self.subTest(day=day):
                self.assertEqual(jobs.run(app, settings, "status", day), expected)
        self.assert_no_posts(fake)

    def test_adjacent_calendar_conflict_excludes_only_the_disputed_completion(self):
        from speediance_mcp.coach import jobs

        for zone, day, start, end in (
            ("Europe/Berlin", "2026-09-01", "2026-08-31T22:15Z", "2026-08-31T23:00Z"),
            ("America/New_York", "2026-08-31", "2026-09-01T01:15Z", "2026-09-01T02:00Z"),
        ):
            for other_id in (5000, 5010):
                with self.subTest(zone=zone, other_id=other_id):
                    app, fake = setup(self)
                    settings = self.settings(app.home)
                    app.coach_timezone = settings.timezone = zone
                    row = dict(fx.HISTORY[0], startTime=start, endTime=end, isFinish=1)
                    fake.routes["GET", fx.HISTORY_PATH] = fx.history_route([row])
                    plan = dict(row, trainingId=other_id, isFinish=0)
                    fake.routes["GET", MONTH_PATH] = calendar_route([{"date": start[:10], "trainingPlanList": [plan]}])
                    valid = other_id != 5000
                    self.assertEqual(jobs.run(app, settings, "status", day), "yes" if valid else "unknown")
                    days = tools.get_calendar(app, day[:7])["days"]
                    self.assertEqual([d["date"] for d in days], [day] if valid else [])
                    self.assert_no_posts(fake)

    def test_status_ignores_health_imports_and_unfinished_reservations(self):
        from speediance_mcp.coach import jobs

        app, fake = setup(self)
        settings = self.settings(app.home)
        fake.routes["GET", fx.HISTORY_PATH] = fx.history_route([
            dict(fx.HISTORY[0], startTime=f"{DATE}T10:00:00", belongUserHealth="1"),
            dict(fx.HISTORY[0], startTime=f"{DATE}T11:00:00", trainingId=5010, isReservation=True, isFinish=0),
        ])
        fake.routes["GET", MONTH_PATH] = calendar_route([{"date": DATE, "trainingPlanList": [
            {"trainingId": 5011, "isReservation": True},
            {"trainingId": 5012, "isFinish": 0, "isReservation": True},
            {"trainingId": 5013, "isFinish": 1, "belongUserHealth": True},
        ]}])
        self.assertEqual(jobs.run(app, settings, "status", DATE), "no")
        self.assert_no_posts(fake)

    def test_status_checks_session_times_against_local_clock_in_both_feeds(self):
        from speediance_mcp.coach import jobs

        for day, now, start, end, expected in (
            (DATE, "12:00+02:00", "18:00", "19:00", "unknown"),
            (DATE, "12:00+02:00", "11:30", "12:30", "unknown"),
            (DATE, "12:00+02:00", "11:30", "10:30", "unknown"),
            (DATE, "12:00+02:00", "11:30", "12:00", "yes"),
            ("2026-03-29", "04:00+02:00", "02:30", "03:30", "unknown"),
            ("2026-10-25", "02:10+01:00", "01:45", "02:45", "unknown"),
            ("2026-10-25", "02:10+01:00", "01:45+02:00", "02:45+01:00", "unknown"),
            ("2026-10-25", "02:10+01:00", "01:45+02:00", "02:45+02:00", "yes"),
        ):
            for raw in (False, True):
                with self.subTest(day=day, start=start, end=end, raw=raw):
                    app, fake = setup(self)
                    settings = self.settings(app.home)
                    settings.timezone = "Europe/Berlin"
                    row = dict(fx.HISTORY[0], startTime=f"{day}T{start}", endTime=f"{day}T{end}")
                    plans = [dict(row, isFinish=1)] if raw else []
                    fake.routes["GET", MONTH_PATH] = calendar_route([{"date": day, "trainingPlanList": plans}])
                    fake.routes["GET", fx.HISTORY_PATH] = [] if raw else [row]
                    clock_time = datetime.fromisoformat(f"{day}T{now}")
                    with patch("speediance_mcp.coach.jobs.datetime") as clock:
                        clock.now.return_value = clock_time
                        self.assertEqual(jobs.run(app, settings, "status", day), expected)
                        if not raw:
                            seen = watch.review(app, clock_time, settings, None)[0]["seen"]
                            self.assertEqual(bool(seen), expected == "yes")
                    self.assert_no_posts(fake)

    def test_status_retains_completed_raw_calendar_entries(self):
        from speediance_mcp.coach import jobs

        app, fake = setup(self)
        fake.routes["GET", fx.HISTORY_PATH] = []
        fake.routes["GET", MONTH_PATH] = calendar_route([{"date": DATE, "trainingPlanList": [
            {"trainingId": 5010, "isFinish": "1"},
        ]}])
        self.assertEqual(jobs.run(app, self.settings(app.home), "status", DATE), "yes")
        self.assert_no_posts(fake)

    def test_coach_uses_original_finish_flags_across_history_consumers(self):
        from speediance_mcp.coach import jobs

        for flags, done in (({}, True), ({"isFinish": "1"}, True), ({"isReservation": "false"}, True),
                            ({"isFinish": 0, "isReservation": True}, False), ({"isFinish": False}, False),
                            ({"isReservation": "1"}, False), ({"belongUserHealth": True, "isFinish": 1}, False)):
            with self.subTest(flags=flags):
                app, fake, settings, today, history, _ = self.followup_fixture()
                history[0].update(flags)
                self.assertEqual(jobs.run(app, settings, "status", "2026-08-31"), "yes" if done else "no")
                self.assertEqual(bool(tools.get_calendar(app, "2026-08")["days"]), done)
                self.assertEqual(watch.review(app, noon(today), settings, None)[0]["seen"], [5000] if done else [])
                self.assert_no_posts(fake)

    def test_uncertain_or_unfinished_history_never_triggers_automatic_writes(self):
        for derive in (False, True):
            for flags in ({"isFinish": 0, "isReservation": True}, {"isReservation": "true"}, {"isFinish": "0"},
                          {"isFinish": None}, {"isFinish": 1.0}, {"isReservation": "unknown", "isFinish": 1}):
                with self.subTest(derive=derive, flags=flags):
                    app, fake, settings, today, history, _ = self.followup_fixture(derive=derive)
                    history[0].update(flags)
                    followup.run(app, noon(today), settings, {}, lambda _: None)
                    self.assert_no_posts(fake)

    def test_unfinished_history_still_blocks_the_target_day(self):
        for derive in (False, True):
            app, fake, settings, today, history, _ = self.followup_fixture(derive=derive)
            history.append(dict(history[0], trainingId=5010, title="Other", startTime=f"{today}T10:00",
                                isReservation=True, isFinish=0))
            followup.run(app, noon(today), settings, {}, lambda _: None)
            self.assert_no_posts(fake)

    def test_today_history_with_an_unrelated_title_blocks_both_writes(self):
        for derive in (False, True):
            with self.subTest(derive=derive):
                app, fake, settings, today, history, _ = self.followup_fixture(derive=derive)
                settings.timezone = "Europe/Berlin"
                history.append(dict(history[0], trainingId=5010, title="Other Custom Workout",
                                    startTime="2026-08-31T22:15:00+00:00", endTime="2026-08-31T23:00:00+00:00"))
                self.assertEqual(followup.run(app, noon(today), settings, {}, lambda _: None), "")
                self.assert_no_posts(fake)

    def test_other_calendar_starts_use_local_days_before_each_write(self):
        for derive, after in ((False, False), (True, False), (True, True)):
            for start, allowed in (("2026-08-31T22:15Z", False), ("2026-08-31T19:15Z", True),
                                   ("invalid", False), ("2026-09-01T10:00", False)):
                with self.subTest(derive=derive, after=after, start=start):
                    app, fake, settings, today, _, store = self.followup_fixture(derive=derive)
                    settings.timezone = "Europe/Berlin"
                    month = fake.routes["GET", MONTH_PATH]

                    def calendar(req, month=month, store=store, after=after, start=start):
                        rows = month(req)
                        if not after or store.posts:
                            for row in rows:
                                if row["date"] == "2026-08-31":
                                    row["trainingPlanList"] = [{"trainingId": 5010, "title": "Other", "isFinish": 1,
                                                                "startTime": start, "endTime": "2026-08-31T23:00Z"}]
                        return rows

                    fake.routes["GET", MONTH_PATH] = calendar
                    followup.run(app, noon(today), settings, {}, lambda _: None)
                    self.assertEqual(len(store.posts), int(derive and (allowed or after)))
                    self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), int(allowed))

    def test_adjacent_utc_month_checked_before_creation_and_booking(self):
        for zone, day, adjacent, conflict, free in (
            ("America/New_York", date(2026, 8, 30), "2026-09-01", "01:15Z", "10:00Z"),
            ("Europe/Berlin", date(2026, 9, 1), "2026-08-31", "22:15Z", "10:00Z"),
        ):
            target = day + followup.DAY
            for derive, after in ((False, False), (True, False), (True, True)):
                for stamp in (conflict, free):
                    with self.subTest(zone=zone, derive=derive, after=after, stamp=stamp):
                        app, fake, settings, _, history, store = self.followup_fixture(
                            derive=derive, days=(str(day), str(target)))
                        settings.timezone = zone
                        settings.schedule = {day.weekday(): "Pull Day", target.weekday(): "Example"}
                        if derive:
                            settings.derive.source, settings.derive.target = day.weekday(), target.weekday()
                        history[0].update(startTime=f"{day}T11:00", endTime=f"{day}T12:00")
                        month = fake.routes["GET", MONTH_PATH]

                        def calendar(req, month=month, store=store, after=after, adjacent=adjacent, stamp=stamp):
                            rows = month(req)
                            if not after or store.posts:
                                for row in rows:
                                    if row["date"] == adjacent:
                                        row["trainingPlanList"] = [{"isReservation": 1, "startTime": f"{adjacent}T{stamp}"}]
                            return rows

                        fake.routes["GET", MONTH_PATH] = calendar
                        followup.run(app, noon(target), settings, {}, lambda _: None)
                        self.assertEqual(len(store.posts), int(derive and (stamp == free or after)))
                        self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), int(stamp == free))

    def test_ambiguous_today_history_blocks_both_writes(self):
        for malformed in (None, "unknown", {"title": "Other Custom Workout"}, {"startTime": "not a date"}):
            with self.subTest(malformed=malformed):
                app, fake, settings, today, history, _ = self.followup_fixture(derive=True)
                history.append(malformed)
                followup.run(app, noon(today), settings, {}, lambda _: None)
                self.assert_no_posts(fake)

    def test_partial_or_failed_history_stops_status_and_each_automatic_write(self):
        from speediance_mcp.coach import jobs

        for status, metadata in ((206, {}), (200, {"hasMore": True}), (200, {"success": False}),
                                 (200, {"pagination": {"total": 2}})):
            for derive, after_create in ((False, False), (True, False), (True, True)):
                with self.subTest(status=status, metadata=metadata, derive=derive, after_create=after_create):
                    app, fake, settings, today, history, store = self.followup_fixture(derive=derive)

                    def response(req, history=history, fake=fake, store=store, after=after_create,
                                 status=status, metadata=metadata):
                        if not fake.calls("GET", fx.TEMPLATES_PATH) or (after and not store.posts):
                            return history
                        return httpx2.Response(status, json={"code": 0, "data": history, **metadata})

                    fake.routes["GET", fx.HISTORY_PATH] = response
                    followup.run(app, noon(today), settings, {}, lambda _: None)
                    self.assertEqual(len(store.posts), int(after_create))
                    self.assertFalse(fake.calls("POST", fx.RESERVE_PATH))
                    with self.assertRaises(SpeedianceError):
                        jobs.run(app, settings, "status", str(today))
                    with self.assertRaises(SpeedianceError):
                        tools.get_calendar(app, "2026-09")
                    with self.assertRaises(SpeedianceError):
                        watch.review(app, noon(today), settings, None)

    def test_duplicate_or_noncanonical_calendar_dates_block_both_writes(self):
        for derive in (False, True):
            for alias in (DATE, "20260901", "2026-W36-2", "2026-08-31", None):
                with self.subTest(derive=derive, alias=alias):
                    app, fake, settings, today, _, _ = self.followup_fixture(derive=derive)
                    month = fake.routes["GET", MONTH_PATH]

                    def ambiguous(req, month=month, alias=alias):
                        rows = month(req)
                        if req.url.params["date"] == "2026-09":
                            rows.append({"date": alias, "trainingPlanList": [{"isReservation": True}]})
                        return rows

                    fake.routes["GET", MONTH_PATH] = ambiguous
                    followup.run(app, noon(today), settings, {}, lambda _: None)
                    self.assert_no_posts(fake)

    def test_calendar_reservation_day_without_plans_is_not_clear(self):
        app, fake, settings, today, _, _ = self.followup_fixture(derive=True)
        calendar = fake.routes["GET", MONTH_PATH]

        def inconsistent_calendar(req):
            return [dict(row, isReservationDay=True) if row["date"] == str(today) else row
                    for row in calendar(req)]

        fake.routes["GET", MONTH_PATH] = inconsistent_calendar
        followup.run(app, noon(today), settings, {}, lambda _: None)
        self.assert_no_posts(fake)

    def test_fresh_history_is_checked_at_both_write_boundaries(self):
        for derive in (False, True):
            with self.subTest(derive=derive):
                app, fake, settings, today, history, store = self.followup_fixture(derive=derive)

                def templates(req, history=history, store=store):
                    history.append(dict(history[0], trainingId=5010, title="Other Custom Workout",
                                        startTime="2026-09-01T10:00", endTime="2026-09-01T11:00"))
                    return store.rows

                fake.routes["GET", fx.TEMPLATES_PATH] = templates
                followup.run(app, noon(today), settings, {}, lambda _: None)
                self.assert_no_posts(fake)

    def test_recheck_source_before_each_automatic_write(self):
        for derive in (False, True):
            for when in (datetime(2026, 8, 31, 13), datetime(2026, 9, 1, 10)):
                for change in (None, {"isFinish": 0, "isReservation": True}, {"trainingId": 5010},
                               {"endTime": "2026-09-01T10:01"}, {"title": "Example"}):
                    with self.subTest(derive=derive, when=when, change=change):
                        app, fake, settings, _, history, store = self.followup_fixture(derive=derive)

                        def inventory(req, history=history, store=store, change=change):
                            if change is None:
                                history.clear()
                            else:
                                history[0].update(change)
                            return store.rows

                        fake.routes["GET", fx.TEMPLATES_PATH] = inventory
                        followup.run(app, when, settings, {}, lambda _: None)
                        self.assert_no_posts(fake)

    def test_source_revoked_after_creation_blocks_booking(self):
        app, fake, settings, today, history, store = self.followup_fixture(derive=True)

        def save(req):
            receipt = store.save(req)
            history[0].update(isFinish=0, isReservation=True)
            return receipt

        fake.routes["POST", fx.SAVE_TEMPLATE_PATH] = save
        followup.run(app, noon(today), settings, {}, lambda _: None)
        self.assertEqual([r.url.path for r in fake.requests if r.method == "POST"], [fx.SAVE_TEMPLATE_PATH])

    def test_active_duration_must_fit_the_elapsed_time_for_reads_and_writes(self):
        from speediance_mcp.coach import jobs

        for derive in (False, True):
            for seconds, done in ((3600, False), (61, False), (60, True), (45, True)):
                with self.subTest(derive=derive, seconds=seconds):
                    app, fake, settings, _, history, _ = self.followup_fixture(derive=derive)
                    history[0].update(trainingTime=seconds, endTime="2026-08-31T11:01")
                    now = datetime.fromisoformat("2026-08-31T11:05Z")
                    with patch("speediance_mcp.coach.jobs.datetime") as clock, patch(
                        "speediance_mcp.coach.tools.datetime", clock
                    ):
                        clock.now.return_value = now
                        status = jobs.run(app, settings, "status", "2026-08-31")
                        self.assertEqual(status, "yes" if done else "unknown")
                        self.assertEqual(bool(tools.get_calendar(app, "2026-08")["days"]), done)
                    result = followup.run(app, now, settings, {}, lambda _: None)
                    if done:
                        self.assertIn("Booked", result)
                    else:
                        self.assert_no_posts(fake)

    def test_calendar_end_without_start_must_allow_a_start_on_the_listed_local_day(self):
        from speediance_mcp.coach import jobs

        for zone, end, expected in (("UTC", "2026-08-31T23:00Z", "unknown"),
                                    ("UTC", "2026-09-01T00:05Z", "unknown"),
                                    ("Europe/Berlin", "2026-08-31T23:00Z", "yes"),
                                    ("UTC", "2026-09-02T00:15Z", "yes")):
            with self.subTest(zone=zone, end=end):
                app, fake = setup(self)
                settings = self.settings(app.home)
                app.coach_timezone = settings.timezone = zone
                raw = {"trainingId": 5010, "isFinish": 1, "endTime": end, "trainingTime": 1800}
                fake.routes["GET", MONTH_PATH] = calendar_route([{"date": DATE, "trainingPlanList": [raw]}])
                fake.routes["GET", fx.HISTORY_PATH] = []
                with patch("speediance_mcp.coach.jobs.datetime") as clock, patch(
                    "speediance_mcp.coach.tools.datetime", clock
                ):
                    clock.now.return_value = datetime.fromisoformat("2026-09-02T12:00Z")
                    self.assertEqual(jobs.run(app, settings, "status", DATE), expected)
                    self.assertEqual(bool(tools.get_calendar(app, DATE[:7])["days"]), expected == "yes")
                self.assert_no_posts(fake)

    def test_calendar_without_start_requires_a_possible_positive_interval_after_merging(self):
        from speediance_mcp.coach import jobs

        duration = {"trainingTime": 1800}
        early = {"endTime": f"{DATE}T00:05Z"}
        for now, fields, expected in (("00:05", [duration], "unknown"),
                                      ("00:30", [duration], "yes"),
                                      ("00:30", [early, duration], "unknown"),
                                      ("00:30", [duration, early], "unknown"),
                                      ("00:30", [{"endTime": f"{DATE}T00:00Z"}], "unknown"),
                                      ("00:30", [{"endTime": f"{DATE}T00:30Z"}, duration], "yes"),
                                      ("00:05", [{}], "yes")):
            with self.subTest(now=now, fields=fields):
                app, fake = setup(self)
                plans = [dict(trainingId=5010, isFinish=1, **values) for values in fields]
                fake.routes["GET", MONTH_PATH] = calendar_route([{"date": DATE, "trainingPlanList": plans}])
                fake.routes["GET", fx.HISTORY_PATH] = []
                with patch("speediance_mcp.coach.jobs.datetime") as clock, patch(
                    "speediance_mcp.coach.tools.datetime", clock
                ):
                    clock.now.return_value = datetime.fromisoformat(f"{DATE}T{now}Z")
                    self.assertEqual(jobs.run(app, self.settings(app.home), "status", DATE), expected)
                    self.assertEqual(bool(tools.get_calendar(app, DATE[:7])["days"]), expected == "yes")
                self.assert_no_posts(fake)

    def test_partial_session_evidence_must_form_one_consistent_interval(self):
        from speediance_mcp.coach import jobs

        for end, expected in (("10:00", "unknown"), ("11:00", "unknown"), ("11:30", "yes")):
            with self.subTest(end=end):
                app, fake = setup(self)
                settings = self.settings(app.home)
                app.coach_timezone = settings.timezone = "Europe/Berlin"
                raw = {"trainingId": "5000", "isFinish": 1, "endTime": f"{DATE}T{end}"}
                fake.routes["GET", MONTH_PATH] = calendar_route([{"date": DATE, "trainingPlanList": [raw]}])
                fake.routes["GET", fx.HISTORY_PATH] = [dict(fx.HISTORY[0], startTime=f"{DATE}T11:00")]
                with patch("speediance_mcp.coach.jobs.datetime") as clock, patch(
                    "speediance_mcp.coach.tools.datetime", clock
                ):
                    clock.now.return_value = datetime.fromisoformat(f"{DATE}T12:00+02:00")
                    self.assertEqual(jobs.run(app, settings, "status", DATE), expected)
                    self.assertEqual(bool(tools.get_calendar(app, DATE[:7])["days"]), expected == "yes")
                self.assert_no_posts(fake)

    def test_history_custom_session_requires_compatible_calendar_category(self):
        from speediance_mcp.coach import jobs

        for derive, after in ((False, False), (True, False), (True, True)):
            for fields, valid in (({"type": 3}, True), ({"type": 4}, False), ({"type": 5}, False),
                                  ({"type": 3, "courseId": 99}, False), ({"type": 3, "templateId": 42}, False)):
                with self.subTest(derive=derive, after=after, fields=fields):
                    app, fake, settings, today, history, store = self.followup_fixture(derive=derive)
                    history[0]["templateId"] = 9001
                    month = fake.routes["GET", MONTH_PATH]
                    day = "2026-08-31"

                    def calendar(req, month=month, after=after, store=store, fields=fields, day=day):
                        rows = month(req)
                        if not after or store.posts:
                            for row in rows:
                                if row["date"] == day:
                                    row["trainingPlanList"] = [dict(trainingId=5000, isFinish=1, title="Pull Day", **fields)]
                        return rows

                    fake.routes["GET", MONTH_PATH] = calendar
                    followup.run(app, noon(today), settings, {}, lambda _: None)
                    self.assertEqual(len(store.posts), int(derive and (valid or after)))
                    self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), int(valid))
                    self.assertEqual(jobs.run(app, settings, "status", day), "yes" if valid else "unknown")

    def test_conflicting_calendar_categories_are_rejected_in_either_order(self):
        from speediance_mcp.coach import jobs

        for extra, valid in (({"type": 4}, False), ({"courseId": 2577}, False), ({"trainingTime": 1800}, True)):
            for reverse in (False, True):
                with self.subTest(extra=extra, reverse=reverse):
                    app, fake, settings, _, history, _ = self.followup_fixture()
                    plans = [dict(trainingId=5000, isFinish=1, **fields) for fields in ({"type": 3}, extra)]
                    if reverse:
                        plans.reverse()
                    day = "2026-08-31"
                    fake.routes["GET", MONTH_PATH] = calendar_route([{"date": day, "trainingPlanList": plans}])
                    self.assertEqual(jobs.run(app, settings, "status", day), "yes" if valid else "unknown")
                    self.assertEqual(bool(tools.get_calendar(app, "2026-08")["days"]), valid)
                    self.assert_no_posts(fake)

    def test_copy_uses_the_same_template_as_the_completed_session_when_named_alike(self):
        for feed in ("history", "calendar"):
            for template_id in (42, 9001):
                with self.subTest(feed=feed, template_id=template_id):
                    app, fake, settings, today, history, _ = self.followup_fixture(derive=True)
                    if feed == "history":
                        history[0]["templateId"] = template_id
                    else:
                        month = fake.routes["GET", MONTH_PATH]
                        def calendar(req, month=month, template_id=template_id):
                            rows = month(req)
                            for row in rows:
                                if row["date"] == "2026-08-31":
                                    row["trainingPlanList"] = [{"trainingId": 5000, "isFinish": 1, "type": 3,
                                                                "templateId": template_id}]
                            return rows
                        fake.routes["GET", MONTH_PATH] = calendar
                    result = followup.run(app, noon(today), settings, {}, lambda _: None)
                    if template_id == 9001:
                        self.assertIn("Booked", result)
                    else:
                        self.assert_no_posts(fake)

    def test_conflicting_source_dates_block_status_and_writes_even_outside_target_window(self):
        from speediance_mcp.coach import jobs

        for derive, after in ((False, False), (True, False), (True, True)):
            for other in (5000, 5010):
                with self.subTest(derive=derive, after=after, other=other):
                    app, fake, settings, today, history, store = self.followup_fixture(derive=derive)
                    fake.routes["GET", fx.HISTORY_PATH] = fx.history_route(history)
                    month = fake.routes["GET", MONTH_PATH]
                    def calendar(req, month=month, store=store, after=after, other=other):
                        rows = month(req)
                        if req.url.params["date"] == "2026-08" and (not after or store.posts):
                            plan = {"trainingId": other, "type": 3, "isFinish": 1, "startTime": "2026-08-30T11:00Z"}
                            rows.append({"date": "2026-08-30", "trainingPlanList": [plan]})
                        return rows
                    fake.routes["GET", MONTH_PATH] = calendar
                    followup.run(app, noon(today), settings, {}, lambda _: None)
                    valid = other != 5000
                    self.assertEqual(len(store.posts), int(derive and (valid or after)))
                    self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), int(valid))
                    for day in ("2026-08-30", "2026-08-31"):
                        self.assertEqual(jobs.run(app, settings, "status", day), "yes" if valid else "unknown")
                    self.assertEqual(len(tools.get_calendar(app, "2026-08")["days"]), 2 if valid else 0)

    def test_conflicting_calendar_times_cannot_confirm_the_same_session(self):
        from speediance_mcp.coach import jobs

        for derive, after in ((False, False), (True, False), (True, True)):
            for start in ("10:00", "18:00"):
                with self.subTest(derive=derive, after=after, start=start):
                    app, fake, settings, _, history, store = self.followup_fixture(derive=derive)
                    month = fake.routes["GET", MONTH_PATH]
                    day = "2026-08-31"

                    def calendar(req, month=month, after=after, store=store, start=start, day=day):
                        rows = month(req)
                        if not after or store.posts:
                            for row in rows:
                                if row["date"] == day:
                                    row["trainingPlanList"] = [{"trainingId": 5000, "isFinish": 1,
                                                                "startTime": f"{day}T{start}"}]
                        return rows

                    fake.routes["GET", MONTH_PATH] = calendar
                    now = datetime(2026, 8, 31, 13)
                    followup.run(app, now, settings, {}, lambda _: None)
                    self.assertEqual(len(store.posts), int(after))
                    self.assertFalse(fake.calls("POST", fx.RESERVE_PATH))
                    with patch("speediance_mcp.coach.jobs.datetime") as clock:
                        clock.now.return_value = now
                        self.assertEqual(jobs.run(app, settings, "status", day), "unknown")
                        self.assertFalse(tools.get_calendar(app, "2026-08")["days"])
                        history.append(dict(history[0], trainingId=5010))
                        self.assertEqual(jobs.run(app, settings, "status", day), "yes")

    def test_end_must_have_passed_in_local_time_including_overnight_sessions(self):
        for start, end, booked in (("2026-08-31T23:45", "2026-09-02T12:00", False),
                                   ("2026-08-31T23:45", "2026-09-01T00:31", False),
                                   ("2026-08-31T21:45Z", "2026-08-31T22:31Z", False),
                                   ("2026-08-31T23:45", "2026-09-01T00:20", True),
                                   ("2026-08-31T21:45Z", "2026-08-31T22:20Z", True)):
            with self.subTest(end=end):
                app, fake, settings, _, history, _ = self.followup_fixture(derive=True)
                settings.timezone = "Europe/Berlin"
                history[0].update(startTime=start, endTime=end)
                result = followup.run(app, datetime(2026, 9, 1, 0, 30), settings, {}, lambda _: None)
                if booked:
                    self.assertIn("Booked", result)
                else:
                    self.assert_no_posts(fake)

    def test_clock_changes_require_explicit_offsets_for_ambiguous_or_missing_times(self):
        for derive in (False, True):
            for day, start, end, now, booked in (
                ("2026-10-25", "01:45", "02:45", "02:10+01:00", False),
                ("2026-10-25", "02:15", "03:15", "04:00+01:00", False),
                ("2026-10-25", "01:45+02:00", "02:45+02:00", "02:10+01:00", True),
                ("2026-10-25", "01:45+02:00", "02:45+01:00", "02:10+01:00", False),
                ("2026-03-29", "01:45", "02:45", "04:00+02:00", False),
                ("2026-03-29", "02:15", "03:45", "04:00+02:00", False),
                ("2026-03-29", "01:45+01:00", "03:15+02:00", "04:00+02:00", True),
            ):
                with self.subTest(derive=derive, day=day, start=start, end=end):
                    target = str(date.fromisoformat(day) + followup.DAY)
                    app, fake, settings, _, history, _ = self.followup_fixture(derive=derive, days=(day, target))
                    settings.timezone = "Europe/Berlin"
                    settings.schedule = {6: "Pull Day", 0: "Example"}
                    if derive:
                        settings.derive.source, settings.derive.target = 6, 0
                    history[0].update(startTime=f"{day}T{start}", endTime=f"{day}T{end}")
                    result = followup.run(app, datetime.fromisoformat(f"{day}T{now}"), settings, {}, lambda _: None)
                    if booked:
                        self.assertIn("Booked", result)
                    else:
                        self.assert_no_posts(fake)

    def test_clear_day_with_stable_inventory_allows_one_creation_and_booking(self):
        app, fake, settings, today, _, _ = self.followup_fixture(derive=True)
        state = {}
        self.assertIn("Booked", followup.run(app, noon(today), settings, state, lambda _: None))
        self.assertEqual(state["status"], "booked")
        self.assertIsNone(state["pending_write"])
        self.assertEqual(followup.run(app, noon(today), settings, state, lambda _: None), "")
        self.assertEqual([r.url.path for r in fake.requests if r.method == "POST"],
                         [fx.SAVE_TEMPLATE_PATH, fx.RESERVE_PATH])

    def test_calendar_and_history_must_be_clear_through_target_before_each_write(self):
        for derive, after_create in ((False, False), (True, False), (True, True)):
            for feed in ("history", "calendar"):
                for day in ("2026-09-01", "2026-09-02"):
                    with self.subTest(derive=derive, after_create=after_create, feed=feed, day=day):
                        app, fake, settings, _, history, store = self.followup_fixture(derive=derive)
                        settings.schedule[2] = settings.schedule.pop(1)
                        if derive:
                            settings.derive.target = 2
                        busy = dict(history[0], trainingId=5010, title="Other", startTime=f"{day}T08:00",
                                    endTime=f"{day}T09:00", isFinish=0, isReservation=True)
                        records = list(history)
                        fake.routes["GET", fx.HISTORY_PATH] = fx.history_route(records)
                        month = fake.routes["GET", MONTH_PATH]
                        plans = []

                        def calendar(req, month=month, plans=plans, day=day):
                            rows = month(req)
                            if req.url.params["date"] == "2026-09":
                                rows.append({"date": "2026-09-02", "trainingPlanList": []})
                            return [dict(row, trainingPlanList=plans) if row["date"] == day else row for row in rows]

                        def occupy(feed=feed, records=records, busy=busy, plans=plans):
                            if feed == "history":
                                records.append(busy)
                            else:
                                plans.append({"trainingId": 5010, "isFinish": 1})

                        def save(req, store=store, occupy=occupy):
                            receipt = store.save(req)
                            occupy()
                            return receipt

                        fake.routes["GET", MONTH_PATH] = calendar
                        fake.routes["POST", fx.SAVE_TEMPLATE_PATH] = save
                        if not after_create:
                            occupy()
                        state = {}
                        followup.run(app, datetime(2026, 8, 31, 13), settings, state, lambda _: None)
                        self.assertEqual(state.get("status"), "occupied")
                        self.assertEqual(len(store.posts), int(after_create))
                        self.assertFalse(fake.calls("POST", fx.RESERVE_PATH))

    def test_last_detail_read_catches_changed_source_with_unchanged_id(self):
        app, fake, settings, today, _, store = self.followup_fixture(derive=True)
        detail = fake.routes["GET", fx.TEMPLATE_DETAIL_PATH]
        def changed(req):
            if len(fake.calls("GET", fx.TEMPLATE_DETAIL_PATH)) == 2:
                store.details["a" * 24]["actionLibraryList"][0]["weights"] = "10,20"
            return detail(req)
        fake.routes["GET", fx.TEMPLATE_DETAIL_PATH] = changed
        followup.run(app, noon(today), settings, {}, lambda _: None)
        self.assert_no_posts(fake)

    def test_copy_validates_original_loads_before_display_defaults(self):
        for weights in (None, "30", "30,", "30,bad", "30,-1", "30,NaN", "30,Infinity", "30,40,50"):
            with self.subTest(weights=weights):
                app, fake, settings, today, _, store = self.followup_fixture(derive=True)
                store.details["a" * 24]["actionLibraryList"][0]["weights"] = weights
                followup.run(app, noon(today), settings, {}, lambda _: None)
                self.assert_no_posts(fake)
        app, _, settings, today, _, store = self.followup_fixture(derive=True)
        store.details["a" * 24]["actionLibraryList"][0]["weights"] = "30,0"
        self.assertIn("Booked", followup.run(app, noon(today), settings, {}, lambda _: None))
        self.assertEqual([float(v) for v in store.posts[0]["actionLibraryList"][0]["weights"].split(",")], [30, 0, 0])

    def test_copy_rejects_conflicting_per_set_rests_before_either_write(self):
        for alternate in ("60,60", "30,20"):
            with self.subTest(alternate=alternate):
                app, fake, settings, today, _, store = self.followup_fixture(derive=True)
                source = store.details["a" * 24]["actionLibraryList"][0]
                source.update(breakTime="20,30", breakTime2=alternate)
                state = {}
                followup.run(app, noon(today), settings, state, lambda _: None)
                self.assertEqual(state["status"], "review")
                self.assert_no_posts(fake)

    def test_copy_preserves_equivalent_or_single_rest_fields(self):
        sequence = "0,30"
        for rests in ({"breakTime": sequence, "breakTime2": "00, 030"}, {"breakTime": sequence},
                      {"breakTime2": sequence}, {"breakTime": sequence, "breakTime2": " "}):
            with self.subTest(rests=rests):
                app, fake, settings, today, _, store = self.followup_fixture(derive=True)
                source = store.details["a" * 24]["actionLibraryList"][0]
                source.pop("breakTime", None)
                source.pop("breakTime2", None)
                source.update(rests)
                self.assertIn("Booked", followup.run(app, noon(today), settings, {}, lambda _: None))
                self.assertEqual([r.url.path for r in fake.requests if r.method == "POST"],
                                 [fx.SAVE_TEMPLATE_PATH, fx.RESERVE_PATH])
                saved = store.posts[0]["actionLibraryList"][0]
                self.assertEqual((saved["breakTime"], saved["breakTime2"]), ("0,30,30", "0,30,30"))

    def test_copy_rejects_lossy_set_conversions_before_either_write(self):
        for change in ({"completionMethod": "2,2", "countType": "2,2"}, {"completionMethod": "1,2"},
                       {"countType": "2,1"}, {"completionMethod": "1,1", "countType": "2,2"},
                       {"level": "1,0"}, {"counterweight2": "0,12"},
                       {"actionLibraryId": 6000, "leftRight": "1,0"}):
            with self.subTest(change=change):
                app, fake, settings, today, _, store = self.followup_fixture(derive=True)
                store.details["a" * 24]["actionLibraryList"][0].update(change)
                group = change.get("actionLibraryId", 3210) // 10
                settings.derive.expected = [(group, 2)]
                settings.derive.desired = [(group, 3)]
                followup.run(app, noon(today), settings, {}, lambda _: None)
                self.assert_no_posts(fake)

    def test_copy_preserves_time_and_repetition_units(self):
        for group, method in ((321, "1"), (900, "2"), (700, "2")):
            with self.subTest(group=group):
                app, fake, settings, today, _, store = self.followup_fixture(derive=True)
                settings.derive.expected = [(group, 2)]
                settings.derive.desired = [(group, 3)]
                source = store.details["a" * 24]["actionLibraryList"][0]
                source.update(actionLibraryId=group * 10, completionMethod=f"{method},{method}",
                              countType=f"{method},{method}", level="3,4" if group == 700 else "0,0")
                if method == "2":
                    source["weights"] = "0,0"
                self.assertIn("Booked", followup.run(app, noon(today), settings, {}, lambda _: None))
                saved = store.posts[0]["actionLibraryList"][0]
                for key in ("completionMethod", "countType"):
                    self.assertEqual(saved[key], ",".join([method] * 3))

    def test_copy_rejects_stale_source_detail(self):
        for change in ({"name": "Changed"}, {"name": None}, {"isDeprecated": True}, {"isDeprecated": "unknown"}):
            with self.subTest(change=change):
                app, fake, settings, today, _, store = self.followup_fixture(derive=True)
                store.details["a" * 24].update(change)
                followup.run(app, noon(today), settings, {}, lambda _: None)
                self.assert_no_posts(fake)

    def test_created_exercise_order_must_match_numerically_before_booking(self):
        for order, verified in ((("2", "10"), True), ((2, "10"), True), (("10", "2"), False),
                                (("2", "02"), False), ((None, "2"), False), (("bad", "2"), False)):
            with self.subTest(order=order):
                app, fake, settings, today, _, store = self.followup_fixture(derive=True)
                store.rows[0]["actionNum"] = 2
                actions = store.details["a" * 24]["actionLibraryList"]
                actions[0]["sort"] = "2"
                actions.insert(0, dict(actions[0], sort="10", actionLibraryId=4160))
                settings.derive.expected = [(321, 2), (416, 2)]
                settings.derive.desired = [(321, 3), (416, 2)]

                def save(req, store=store, order=order):
                    receipt = store.save(req)
                    result = store.details[store.rows[-1]["code"]]["actionLibraryList"]
                    for movement, index in zip(result, order, strict=True):
                        movement["sort"] = index
                    return receipt

                fake.routes["POST", fx.SAVE_TEMPLATE_PATH] = save
                state = {}
                followup.run(app, noon(today), settings, state, lambda _: None)
                self.assertEqual(len(store.posts), 1)
                self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), int(verified))
                if verified:
                    self.assertIsNone(state["pending_write"])
                else:
                    self.assertEqual(state["pending_write"]["operation"], "create")

    def test_copy_count_must_agree_at_every_inventory_before_booking(self):
        for conflict_at in (1, 2, 3):
            with self.subTest(conflict_at=conflict_at):
                app, fake, settings, today, _, store = self.followup_fixture(derive=True)
                reads = 0

                def inventory(req, store=store, conflict_at=conflict_at):
                    nonlocal reads
                    if store.posts:
                        reads += 1
                        if reads == conflict_at:
                            return [store.rows[0], dict(store.rows[1], actionNum=2)]
                    return store.rows

                fake.routes["GET", fx.TEMPLATES_PATH] = inventory
                state = {}
                followup.run(app, noon(today), settings, state, lambda _: None)
                self.assertEqual(reads, conflict_at)
                self.assertEqual(state["pending_write"]["operation"], "create")
                self.assertEqual([r.url.path for r in fake.requests if r.method == "POST"], [fx.SAVE_TEMPLATE_PATH])

    def test_conflicting_creation_detail_holds_booking(self):
        for change in ({"name": "Changed"}, {"isDeprecated": True}):
            with self.subTest(change=change):
                app, fake, settings, today, _, store = self.followup_fixture(derive=True)
                def save(req, store=store, change=change):
                    receipt = store.save(req)
                    store.details[store.rows[-1]["code"]].update(change)
                    return receipt
                fake.routes["POST", fx.SAVE_TEMPLATE_PATH] = save
                state = {}
                followup.run(app, noon(today), settings, state, lambda _: None)
                self.assertEqual(state["pending_write"]["operation"], "create")
                self.assertEqual([r.url.path for r in fake.requests if r.method == "POST"], [fx.SAVE_TEMPLATE_PATH])

    def test_copy_checks_active_source_at_final_inventory(self):
        for change in ({"name": "Changed"}, {"id": 9101}, {"code": "c" * 24}, {"isDeprecated": True}, None):
            with self.subTest(change=change):
                app, fake, settings, today, _, store = self.followup_fixture(derive=True)
                calls = 0

                def inventory(req, change=change, store=store):
                    nonlocal calls
                    calls += 1
                    if calls == 3:
                        if change is None:
                            return [*store.rows, dict(store.rows[0], id=9100, code="b" * 24)]
                        return [{**store.rows[0], **change}]
                    return store.rows

                fake.routes["GET", fx.TEMPLATES_PATH] = inventory
                followup.run(app, noon(today), settings, {}, lambda _: None)
                self.assertEqual(calls, 3)
                self.assert_no_posts(fake)

    def test_create_baseline_still_requires_target_and_alias_absence(self):
        for competing in ("Example", "New LEGACY EXAMPLE template"):
            with self.subTest(competing=competing):
                app, fake, settings, today, _, store = self.followup_fixture(derive=True)
                calls = 0

                def templates(req, store=store, competing=competing):
                    nonlocal calls
                    calls += 1
                    # Initial inventory, source detail selection, then create's baseline.
                    if calls == 3:
                        store.rows.append({"id": 9100, "code": "b" * 24, "name": competing})
                    return store.rows

                fake.routes["GET", fx.TEMPLATES_PATH] = templates
                followup.run(app, noon(today), settings, {}, lambda _: None)
                self.assertGreaterEqual(calls, 3)
                self.assert_no_posts(fake)

    def test_booking_uses_same_active_unique_template_at_final_read(self):
        for change in ("duplicate", "case variant", "disabled", "unknown flag", "different ID", "different code"):
            with self.subTest(change=change):
                app, fake, settings, today, _, store = self.followup_fixture()
                calls = 0

                def inventory(req, change=change, store=store):
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        if change in ("duplicate", "case variant"):
                            store.rows.append({"id": 9200, "code": "c" * 24,
                                               "name": "Example" if change == "duplicate" else " example "})
                        else:
                            field, value = {"disabled": ("isDeprecated", "true"),
                                            "unknown flag": ("isDeprecated", "unknown"),
                                            "different ID": ("id", 9200), "different code": ("code", "c" * 24)}[change]
                            store.rows[-1][field] = value
                    return store.rows

                fake.routes["GET", fx.TEMPLATES_PATH] = inventory
                followup.run(app, noon(today), settings, {}, lambda _: None)
                self.assertGreaterEqual(calls, 2)
                self.assert_no_posts(fake)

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

        for status in ("booking", "creating", "created", "review"):
            with self.subTest(status=status):
                app, fake, settings, today, _, _ = self.followup_fixture()
                path = app.home / "followup.json"
                save(path, {"day": "2026-08-24", "target": "2026-08-25", "status": status})
                with patch("speediance_mcp.coach.jobs.datetime") as clock:
                    clock.now.return_value = datetime.combine(today, datetime.min.time())
                    run(app, settings, "followup")
                    original = path.read_bytes()
                    for _ in range(3):
                        run(app, settings, "followup")
                        self.assertEqual(path.read_bytes(), original)
                self.assert_no_posts(fake)

    def test_unconfirmed_write_blocks_newer_training_until_local_resolution(self):
        from speediance_mcp.coach.jobs import run, save

        for derive in (False, True):
            with self.subTest(derive=derive):
                app, fake, settings, today, history, store = self.followup_fixture(derive=derive)
                endpoint = fx.SAVE_TEMPLATE_PATH if derive else fx.RESERVE_PATH
                original_route = fake.routes["POST", endpoint]
                path = app.home / "followup.json"
                fake.routes["POST", endpoint] = True  # Acknowledgement without matching read-back.
                with patch("speediance_mcp.coach.jobs.datetime") as clock:
                    clock.now.return_value = datetime.combine(today, datetime.min.time())
                    run(app, settings, "followup")
                    self.assertEqual([r.url.path for r in fake.requests if r.method == "POST"], [endpoint])
                    unresolved = path.read_bytes()
                    fake.routes["POST", endpoint] = original_route
                    if derive:
                        store.rows.append({"id": 9100, "code": "b" * 24, "name": "Example"})
                    clock.now.return_value = datetime(2026, 9, 8)
                    history.append(dict(history[0], trainingId=5010,
                                        startTime="2026-09-07T11:00", endTime="2026-09-07T12:00"))
                    for _ in range(3):
                        fake.requests.clear()
                        run(app, settings, "followup")
                        self.assert_no_posts(fake)
                        self.assertEqual(path.read_bytes(), unresolved)
                    state = json.loads(unresolved)
                    self.assertEqual(state["pending_write"]["operation"], "create" if derive else "book")
                    save(path, {**state, "pending_write": None, "status": "review"})
                    # The reviewed source is already consumed, even if it is still today's candidate.
                    clock.now.return_value = datetime.combine(today, datetime.min.time())
                    run(app, settings, "followup")
                    self.assert_no_posts(fake)
                    clock.now.return_value = datetime(2026, 9, 8)
                    self.assertIn("Booked", run(app, settings, "followup"))
                    written, = fake.calls("POST", fx.RESERVE_PATH)
                    self.assertEqual(json.loads(written.content)["thatDay"], "2026-09-08")
                    self.assertFalse(fake.calls("POST", fx.SAVE_TEMPLATE_PATH))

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
            return followup.run(app, noon(fx.TODAY), settings, state, lambda s: saved.append(s.copy()))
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
