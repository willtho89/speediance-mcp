from __future__ import annotations

import asyncio
import unittest
from dataclasses import replace

import httpx2
from mcp.server.mcpserver.exceptions import ToolError

from speediance_mcp.config import save_credentials
from speediance_mcp.server import build_server
from speediance_mcp.speediance.client import AuthExpired, SpeedianceError
from speediance_mcp.tools import calendar, workouts
from tests import fixtures as fx
from tests.helpers import CREDS, api_error, make_app
from tests.test_tools_workouts import PUSH, TemplateStore

DATE = "2026-09-01"
MONTH_PATH = "/api/app/v5/trainingCalendar/monthNew"


def responses(items):
    snapshots = iter(items)
    return lambda _: next(snapshots)


class TestTemplateIdentity(unittest.TestCase):
    def test_template_snapshot_requests_a_counted_page(self):
        # Speediance returns total=0 for pageSize=-1 even with a nonempty result.
        def templates(request):
            size = int(request.url.params["pageSize"])
            total = 0 if size == -1 else len(fx.TEMPLATES)
            return httpx2.Response(200, json={"code": 0, "data": fx.TEMPLATES, "total": total})

        routes = fx.standard_routes()
        routes["GET", fx.TEMPLATES_PATH] = templates
        app, fake = make_app(self, routes)
        result = workouts.get_workout(app=app, code=fx.TEMPLATES[0]["code"])
        self.assertEqual(result["id"], fx.TEMPLATES[0]["id"])
        self.assertEqual(len(fake.calls("GET", fx.TEMPLATES_PATH)), 1)
        self.assert_no_writes(fake)

    def test_full_page_without_count_or_with_conflicting_count_cannot_select_a_target(self):
        def templates(request):
            size = max(1, int(request.url.params["pageSize"]))
            rows = [{"id": i, "code": f"template-{i}"} for i in range(1, size + 1)]
            return httpx2.Response(200, json={"code": 0, "data": rows})

        for answer in (templates, httpx2.Response(200, json={"code": 0, "total": 0, "data": fx.TEMPLATES})):
            with self.subTest(answer=answer):
                app, fake = make_app(self, {("GET", fx.TEMPLATES_PATH): answer})
                with self.assertRaisesRegex(ToolError, "workout template list"):
                    workouts.delete_workout(app, 1)
                self.assert_no_writes(fake)

    def test_large_inventory_is_read_again_as_one_complete_snapshot(self):
        rows = [{"id": n, "code": f"template-{n}"} for n in range(1, 101)]
        rows.append(fx.TEMPLATES[0])

        def page(request):
            size = int(request.url.params["pageSize"])
            return httpx2.Response(200, json={"code": 0, "data": rows[:size], "total": len(rows)})

        routes = fx.standard_routes()
        routes["GET", fx.TEMPLATES_PATH] = page
        app, fake = make_app(self, routes)
        result = workouts.get_workout(app, fx.TEMPLATES[0]["code"])
        self.assertEqual(result["id"], fx.TEMPLATES[0]["id"])
        calls = fake.calls("GET", fx.TEMPLATES_PATH)
        self.assertEqual([r.url.params["pageNo"] for r in calls], ["1", "1"])
        self.assert_no_writes(fake)

    def test_server_truncation_still_blocks_a_write_after_one_larger_read(self):
        rows = [{"id": n, "code": f"template-{n}"} for n in range(1, 101)]
        page = httpx2.Response(200, json={"code": 0, "data": rows, "total": 101})
        app, fake = make_app(self, {("GET", fx.TEMPLATES_PATH): page})
        with self.assertRaisesRegex(ToolError, "workout template list"):
            workouts.delete_workout(app, 1)
        self.assertEqual(len(fake.requests), 2)
        self.assert_no_writes(fake)

    def test_scope_wrapper_keeps_keyword_app_argument(self):
        app, fake = make_app(self)
        with self.assertRaisesRegex(ToolError, "No workout template"):
            workouts.delete_workout(app=app, template_id="absent")
        self.assert_no_writes(fake)

    def test_code_id_collision_refuses_every_targeted_mutation_without_writes(self):
        rows = [{"id": 7, "code": "42"}, {"id": 42, "code": "other"}]
        actions = {
            "delete": lambda app, handle: workouts.delete_workout(app, handle),
            "update": lambda app, handle: workouts.update_workout(app, handle, name="Edited"),
            "schedule": lambda app, handle: calendar.schedule_workout(app, DATE, handle),
            "schedule_remove": lambda app, handle: calendar.schedule_workout(app, DATE, handle, add=False),
            "unschedule": lambda app, handle: calendar.unschedule_workout(app, DATE, handle),
        }
        for order, template_rows in enumerate((rows, rows[::-1])):
            for handle in (42, "42"):
                for name, action in actions.items():
                    with self.subTest(order=order, handle=handle, action=name):
                        routes = fx.standard_routes()
                        routes.update({
                            ("GET", fx.TEMPLATES_PATH): template_rows,
                            ("GET", fx.TEMPLATE_DETAIL_PATH): lambda r: {
                                **fx.TEMPLATE_9001,
                                **next(row for row in rows if row["code"] == r.url.params["code"]),
                            },
                            ("POST", fx.SAVE_TEMPLATE_PATH): True,
                            ("DELETE", fx.DELETE_TEMPLATE_PATH): True,
                            ("POST", fx.RESERVE_PATH): True,
                        })
                        app, fake = make_app(self, routes)
                        self.addCleanup(self.assert_no_writes, fake)
                        with self.assertRaisesRegex(ToolError, "ambiguous"):
                            action(app, handle)

    def test_get_rejects_the_same_collision_before_reading_detail(self):
        rows = [{"id": 7, "code": "42"}, {"id": 42, "code": "other"}]
        for template_rows in (rows, rows[::-1]):
            with self.subTest(rows=template_rows):
                routes = fx.standard_routes()
                routes[("GET", fx.TEMPLATES_PATH)] = template_rows
                app, fake = make_app(self, routes)
                with self.assertRaisesRegex(ToolError, "ambiguous"):
                    workouts.get_workout(app, "42")
                self.assertEqual(fake.calls("GET", fx.TEMPLATE_DETAIL_PATH), [])

    def test_get_rejects_each_conflicting_detail_identity(self):
        code = fx.TEMPLATES[0]["code"]
        for field, value, error in (("id", 7, "id"), ("code", "different", "code"),
                                    ("deviceType", 2, "device type")):
            with self.subTest(field=field):
                routes = fx.standard_routes()
                routes[("GET", fx.TEMPLATE_DETAIL_PATH)] = {**fx.TEMPLATE_9001, field: value}
                app, fake = make_app(self, routes)
                with self.assertRaisesRegex(ToolError, rf"conflicting {error}\b"):
                    workouts.get_workout(app, code)
                request, = fake.calls("GET", fx.TEMPLATE_DETAIL_PATH)
                self.assertEqual(request.url.params["code"], code)
                self.assert_no_writes(fake)

    def test_get_accepts_detail_with_one_matching_identity(self):
        code = fx.TEMPLATES[0]["code"]
        for kept in ("id", "code"):
            with self.subTest(kept=kept):
                routes = fx.standard_routes()
                detail = {**fx.TEMPLATE_9001, "id": "9001", "deviceType": "1"}
                del detail["id" if kept == "code" else "code"]
                routes[("GET", fx.TEMPLATE_DETAIL_PATH)] = detail
                app, _ = make_app(self, routes)
                result = workouts.get_workout(app, code)
                self.assertEqual(result[kept], detail[kept])
                self.assertEqual(result["name"], detail["name"])
                self.assertEqual(len(result["exercises"]), 1)

    def test_invalid_snapshots_and_duplicate_selected_identities_refuse_delete(self):
        row = {"id": 1, "code": "target"}
        for rows in (None, {}, False, "", [row, None], [row, row],
                     [row, {"id": "1", "code": "different"}], [row, {"id": 2, "code": "target"}],
                     *([row, {"id": invalid, "code": "unrelated"}]
                       for invalid in (0, -1, True, 2.0, "02", "+2", " 2", "２", None)),
                     [{**row, "deviceType": 2}],
                     *([row, {"id": 2, "code": invalid}] for invalid in ("", "  ", 42, None))):
            with self.subTest(rows=rows):
                app, fake = make_app(self, {("GET", fx.TEMPLATES_PATH): rows,
                                            ("DELETE", fx.DELETE_TEMPLATE_PATH): True})
                self.addCleanup(self.assert_no_writes, fake)
                with self.assertRaises(ToolError):
                    workouts.delete_workout(app, "target")

    def test_invalid_handles_do_not_match_real_rows(self):
        rows = [{"id": 1, "code": "True"}, {"id": 2, "code": "1.0"}, {"id": 3, "code": "[]"}]
        for handle in (True, 1.0, [], None, " \t", 0, -1):
            with self.subTest(handle=handle):
                app, fake = make_app(self, {("GET", fx.TEMPLATES_PATH): rows,
                                            ("DELETE", fx.DELETE_TEMPLATE_PATH): True})
                with self.assertRaises(ToolError):
                    workouts.delete_workout(app, handle)
                self.assertEqual(fake.requests, [])

    def test_valid_handles_select_one_pair(self):
        for handle, row in (("  stable  ", {"id": "7", "code": "stable"}),
                            ("  7  ", {"id": 7, "code": "stable"}),
                            (7, {"id": 7, "code": "stable"}),
                            ("42", {"id": 7, "code": "42"}),
                            (42, {"id": 7, "code": "42"}),
                            ("42", {"id": 42, "code": "42"}),
                            ("042", {"id": 42, "code": "042"}),
                            (" exact ", {"id": 7, "code": " exact "})):
            with self.subTest(handle=handle, row=row):
                snapshots = responses([[row], []])
                app, fake = make_app(self, {("GET", fx.TEMPLATES_PATH): snapshots,
                                            ("DELETE", fx.DELETE_TEMPLATE_PATH): True})
                self.assertEqual(workouts.delete_workout(app, handle), {
                    "deleted": True, "code": row["code"], "name": None,
                })
                request, = fake.calls("DELETE", fx.DELETE_TEMPLATE_PATH)
                self.assertEqual(request.url.params["ids"], str(row["id"]))

    def test_mcp_does_not_coerce_bool_or_float_to_a_template_id(self):
        routes = fx.standard_routes()
        row = {**fx.TEMPLATES[0], "id": 1}
        routes[("GET", fx.TEMPLATES_PATH)] = [row]
        routes[("GET", fx.TEMPLATE_DETAIL_PATH)] = {**fx.TEMPLATE_9001, "id": 1}
        routes[("POST", fx.SAVE_TEMPLATE_PATH)] = True
        app, fake = make_app(self, routes)
        server = build_server(app)
        for handle in (True, 1.0):
            for name, args in (("delete_workout", {}), ("update_workout", {"name": "Edited"})):
                with self.subTest(handle=handle, tool=name):
                    with self.assertRaises(ToolError):
                        asyncio.run(server.call_tool(name, {"template_id": handle, **args}))
        self.assert_no_writes(fake)

    def assert_no_writes(self, fake):
        self.assertEqual([r for r in fake.requests if r.method in {"POST", "DELETE"}], [])


class TestUpdateIdentity(unittest.TestCase):
    def test_get_rejects_a_detail_marked_partial_in_the_payload(self):
        code = fx.TEMPLATES[0]["code"]
        for marker in ({"isPartial": True}, {"isComplete": False}):
            with self.subTest(marker=marker):
                routes = fx.standard_routes()
                routes[("GET", fx.TEMPLATE_DETAIL_PATH)] = {**fx.TEMPLATE_9001, **marker}
                app, _ = make_app(self, routes)
                with self.assertRaisesRegex(SpeedianceError, "partial template detail"):
                    workouts.get_workout(app, code)

    @staticmethod
    def partial_details():
        yield 206, {}, {}, {}
        yield 200, {"Content-Range": "items 0-0/2"}, {}, {}
        yield 200, {}, {"partial": True}, {}
        yield 200, {}, {"pagination": {"isPartial": True}}, {}
        complete = {"pageNo": 1, "totalPages": 1, "complete": True}
        for marker in (
            {"pageNo": 1, "totalPages": 2},
            {"pageNo": "2", "totalPages": "2", "hasNext": False},
            {"pageNo": 2, "totalPages": 1},
        ):
            yield 200, {}, {**marker, "pagination": complete}, {}
            yield 200, {}, {**complete, "pagination": marker}, {}
            yield 200, {}, complete, marker
            yield 200, {}, complete, {**complete, "pagination": marker}
        yield 200, {}, {"totalPages": 1}, {"pagination": {"totalPages": 0}}
        yield 200, {}, {"pagination": {"totalPages": 2}}, complete
        for flag, value in (("complete", "false"), ("isComplete", 0)):
            marker = {**complete, flag: value}
            yield 200, {}, marker, complete
            yield 200, {}, {**complete, "pagination": marker}, complete
            yield 200, {}, complete, marker
            yield 200, {}, complete, {**complete, "pagination": marker}

    def test_partial_detail_cannot_drop_an_exercise_when_renaming(self):
        for status, headers, envelope, data in self.partial_details():
            with self.subTest(status=status, headers=headers, envelope=envelope, data=data):
                store = TemplateStore()
                row = store.rows[0]
                row.pop("actionNum")
                detail = store.details[row["code"]]
                first, = detail["actionLibraryList"]
                second = {**first, "sort": 2}
                detail["actionLibraryList"].append(second)
                routes = store.routes()
                routes[("GET", fx.TEMPLATE_DETAIL_PATH)] = httpx2.Response(status, headers=headers, json={
                    "code": 0, "data": {**detail, "actionLibraryList": [first], **data}, **envelope,
                })
                app, fake = make_app(self, routes)
                try:
                    with self.assertRaisesRegex(ToolError, "workout template detail"):
                        workouts.update_workout(app, row["code"], name="Edited")
                finally:
                    self.assertEqual([r for r in fake.requests if r.method in {"POST", "DELETE"}], [])
                    self.assertEqual(store.details[row["code"]]["actionLibraryList"], [first, second])

    def test_partial_detail_readback_does_not_verify_a_rename(self):
        for status, headers, envelope, data in self.partial_details():
            with self.subTest(status=status, headers=headers, envelope=envelope, data=data):
                store = TemplateStore()
                row = store.rows[0]
                routes = store.routes()
                key = ("GET", fx.TEMPLATE_DETAIL_PATH)
                original = routes[key]

                def detail(request, original=original, store=store, status=status, headers=headers,
                           data=data, envelope=envelope):
                    body = original(request)
                    if not store.posts:
                        return body
                    return httpx2.Response(status, headers=headers, json={
                        "code": 0, "data": {**body, **data}, **envelope,
                    })

                routes[key] = detail
                app, fake = make_app(self, routes)
                result = workouts.update_workout(app, row["code"], name="Edited")
                self.assertFalse(result["verified"])
                self.assertIn("before retrying", result["warning"])
                self.assertEqual([r.method for r in fake.requests if r.method in {"POST", "DELETE"}], ["POST"])
                self.assertEqual(len(fake.calls(*key)), 2)

    def test_complete_detail_metadata_allows_rename_without_losing_exercises(self):
        store = TemplateStore()
        row = store.rows[0]
        row.pop("actionNum")
        entries = store.details[row["code"]]["actionLibraryList"]
        first, = entries
        entries.append({**first, "sort": 2})
        routes = store.routes()
        key = ("GET", fx.TEMPLATE_DETAIL_PATH)
        original = routes[key]

        def detail(request):
            return httpx2.Response(200, json={
                "code": 0, "pageNo": 1, "complete": True,
                "pagination": {"totalPages": 1, "hasMore": False},
                "data": {**original(request), "isComplete": True, "totalPages": "1",
                         "pagination": {"pageNo": "1", "nextPage": None}},
            })

        routes[key] = detail
        app, fake = make_app(self, routes)
        result = workouts.update_workout(app, row["code"], name="Edited")
        self.assertTrue(result["verified"])
        saved, = store.posts
        self.assertEqual(saved["name"], "Edited")
        self.assertEqual(len(saved["actionLibraryList"]), 2)
        self.assertEqual(len(store.details[row["code"]]["actionLibraryList"]), 2)
        self.assertEqual(len(fake.calls(*key)), 2)

    def test_update_does_not_verify_a_conflicting_receipt(self):
        code = fx.TEMPLATES[0]["code"]
        for receipt in ({"deviceType": 2}, {"code": "different"}, {"id": 7}):
            with self.subTest(receipt=receipt):
                store = TemplateStore()
                routes = store.routes()

                def save(request, store=store, receipt=receipt):
                    store.save(request)
                    return receipt

                routes[("POST", fx.SAVE_TEMPLATE_PATH)] = save
                app, fake = make_app(self, routes)
                try:
                    result = workouts.update_workout(app, code, name="Edited")
                except ToolError as exc:
                    self.assertIn("before retrying", str(exc))
                else:
                    self.assertFalse(result["verified"])
                    self.assertIn("receipt", " ".join(result["mismatches"]))
                self.assertEqual(len(fake.calls("POST", fx.SAVE_TEMPLATE_PATH)), 1)

    def test_conflicting_template_device_cannot_override_the_pinned_device(self):
        code = fx.TEMPLATES[0]["code"]
        for value in (2, "2", True, 1.0, "01", ""):
            with self.subTest(value=value):
                store = TemplateStore()
                store.details[code]["deviceType"] = value
                app, fake = make_app(self, store.routes())
                with self.assertRaisesRegex(ToolError, "device"):
                    workouts.update_workout(app, code, name="Edited")
                self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_bad_detail_identity_prevents_update(self):
        code = fx.TEMPLATES[0]["code"]
        for identity in ({}, {"id": None, "code": code}, {"id": 9001, "code": None},
                         {"id": "09001", "code": code}, {"id": 9001.0, "code": code},
                         {"id": True, "code": code}, {"id": 9001, "code": ""},
                         {"id": 9001, "code": code.upper()}, {"id": 42, "code": code}):
            with self.subTest(identity=identity):
                store = TemplateStore()
                detail = store.details[code]
                del detail["id"], detail["code"]
                detail.update(identity)
                app, fake = make_app(self, store.routes())
                with self.assertRaises(ToolError):
                    workouts.update_workout(app, code, name="Edited")
                self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_detail_can_echo_one_matching_identity(self):
        code = fx.TEMPLATES[0]["code"]
        for identity in ({"id": "9001"}, {"code": code}):
            with self.subTest(identity=identity):
                store = TemplateStore()
                detail = store.details[code]
                del detail["id"], detail["code"]
                detail.update(identity)
                app, fake = make_app(self, store.routes())
                self.assertTrue(workouts.update_workout(app, code, name="Edited")["verified"])
                self.assertEqual(len(fake.calls("POST", fx.SAVE_TEMPLATE_PATH)), 1)

    def test_prewrite_refresh_rejects_replaced_or_newly_ambiguous_template(self):
        row = fx.TEMPLATES[0]
        for latest in ([], [{**row, "id": 9002}], [{**row, "code": "other"}],
                       [row, {"id": 7, "code": "9001"}], [row, {"id": 9001, "code": "other"}],
                       [row, {"id": 7, "code": row["code"]}], [row, row], None):
            with self.subTest(latest=latest):
                store = TemplateStore()
                routes = store.routes()
                snapshots = responses([[row], latest, [row]])
                routes[("GET", fx.TEMPLATES_PATH)] = snapshots
                app, fake = make_app(self, routes)
                with self.assertRaises(ToolError):
                    workouts.update_workout(app, "9001", name="Edited")
                self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_exercise_update_rejects_an_unusable_name_in_either_snapshot(self):
        for fields in ({}, {"name": None}, {"name": 42}, {"name": ""}, {"name": " \t"}):
            for invalid_first in (True, False):
                with self.subTest(fields=fields, invalid_first=invalid_first):
                    store = TemplateStore()
                    row = store.rows[0]
                    nameless = {k: v for k, v in row.items() if k != "name"}
                    invalid = {**nameless, **fields}
                    first, latest = (invalid, row) if invalid_first else (row, invalid)
                    routes = store.routes()
                    routes[("GET", fx.TEMPLATES_PATH)] = responses([[first], [latest], [row]])
                    app, fake = make_app(self, routes)
                    try:
                        with self.assertRaisesRegex(ToolError, "name"):
                            workouts.update_workout(app, row["code"], exercises=PUSH[:1])
                    finally:
                        self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_exercise_update_rejects_a_changed_name_for_the_same_template(self):
        for latest_name in ("Edited elsewhere", f"{fx.TEMPLATES[0]['name']} "):
            with self.subTest(latest_name=latest_name):
                store = TemplateStore()
                row = store.rows[0]
                routes = store.routes()
                routes[("GET", fx.TEMPLATES_PATH)] = responses([[row], [{**row, "name": latest_name}], [row]])
                app, fake = make_app(self, routes)
                try:
                    with self.assertRaisesRegex(ToolError, "name.*changed"):
                        workouts.update_workout(app, row["code"], exercises=PUSH[:1])
                finally:
                    self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])
                self.assertEqual(len(fake.calls("GET", fx.TEMPLATES_PATH)), 2)

    def test_prewrite_refresh_checks_exercise_count_when_preserving_stored_exercises(self):
        for latest_count, exercises, blocked in ((2, None, True), ("1", None, False), (2, PUSH[:2], False)):
            with self.subTest(latest_count=latest_count, replacement=exercises is not None):
                store = TemplateStore()
                row = store.rows[0]
                routes = store.routes()
                routes[("GET", fx.TEMPLATES_PATH)] = responses([
                    [row], [{**row, "actionNum": latest_count}], [{**row, "name": "Edited"}],
                ])
                app, fake = make_app(self, routes)
                if blocked:
                    try:
                        with self.assertRaisesRegex(ToolError, "disagree on the number of exercises"):
                            workouts.update_workout(app, row["code"], name="Edited")
                    finally:
                        self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])
                    self.assertEqual(len(fake.calls("GET", fx.TEMPLATES_PATH)), 2)
                else:
                    result = workouts.update_workout(app, row["code"], name="Edited", exercises=exercises)
                    self.assertTrue(result["verified"])
                    post, = store.posts
                    self.assertEqual(post["id"], row["id"])
                    self.assertEqual(len(post["actionLibraryList"]), 1 if exercises is None else len(exercises))
                    self.assertEqual(len(fake.calls("POST", fx.SAVE_TEMPLATE_PATH)), 1)

    def test_postwrite_missing_ambiguous_or_malformed_row_does_not_read_detail_again(self):
        row = fx.TEMPLATES[0]
        edited = {**row, "name": "Edited"}
        for readback in ([], [edited, edited], [edited, {**edited, "id": 42}],
                         [edited, {**edited, "code": "other"}], [edited, None], False):
            with self.subTest(readback=readback):
                store = TemplateStore()
                routes = store.routes()
                snapshots = responses([[row], [row], readback])
                routes[("GET", fx.TEMPLATES_PATH)] = snapshots
                app, fake = make_app(self, routes)
                got = workouts.update_workout(app, 9001, name="Edited")
                self.assertEqual((got["id"], got["code"], got["name"], got["verified"], got["exercises"]),
                                 (row["id"], row["code"], None, False, 1))
                self.assertTrue(got["mismatches"])
                self.assertIn("before retrying", got["warning"])
                self.assertEqual(len(fake.calls("POST", fx.SAVE_TEMPLATE_PATH)), 1)
                self.assertEqual(len(fake.calls("GET", fx.TEMPLATE_DETAIL_PATH)), 1)

    def test_postwrite_malformed_supplied_identity_is_not_verified(self):
        row = fx.TEMPLATES[0]
        for invalid in ({"id": None}, {"code": " "}, {"id": 9001.0}, {"id": "09001"}, {"deviceType": 2}):
            with self.subTest(invalid=invalid):
                store = TemplateStore()
                routes = store.routes()
                detail = routes[("GET", fx.TEMPLATE_DETAIL_PATH)]
                routes[("GET", fx.TEMPLATE_DETAIL_PATH)] = (
                    lambda r, detail=detail, invalid=invalid, store=store:
                    {**detail(r), **(invalid if store.posts else {})}
                )
                app, fake = make_app(self, routes)
                got = workouts.update_workout(app, row["code"], name="Edited")
                self.assertIs(got["verified"], False)
                self.assertEqual(len(fake.calls("POST", fx.SAVE_TEMPLATE_PATH)), 1)

    def test_postwrite_unsuccessful_detail_http_status_is_not_verified(self):
        store = TemplateStore()
        routes = store.routes()
        detail = routes[("GET", fx.TEMPLATE_DETAIL_PATH)]

        def respond(request):
            data = detail(request)
            return httpx2.Response(409, json={"code": 0, "data": data}) if store.posts else data

        routes[("GET", fx.TEMPLATE_DETAIL_PATH)] = respond
        app, fake = make_app(self, routes)
        result = workouts.update_workout(app, 9001, name="Edited")
        self.assertIs(result["verified"], False)
        self.assertEqual(len(fake.calls("POST", fx.SAVE_TEMPLATE_PATH)), 1)


class TestCreateIdentity(unittest.TestCase):
    def test_create_checks_a_save_receipt_that_supplies_identity(self):
        for receipt, verified in (({"id": "9002"}, True), ({"id": 8}, False),
                                  ({"code": "another"}, False), ({"id": True}, False),
                                  ({"deviceType": 2}, False)):
            with self.subTest(receipt=receipt):
                store = TemplateStore()
                routes = store.routes()

                def save(request, store=store, receipt=receipt):
                    store.save(request)
                    return receipt

                routes[("POST", fx.SAVE_TEMPLATE_PATH)] = save
                app, fake = make_app(self, routes)
                if verified:
                    self.assertTrue(workouts.create_workout(app, "New", PUSH[:1])["verified"])
                else:
                    with self.assertRaisesRegex(ToolError, "receipt.*before retrying"):
                        workouts.create_workout(app, "New", PUSH[:1])
                    self.assertFalse(fake.calls("GET", fx.TEMPLATE_DETAIL_PATH))
                self.assertEqual(len(fake.calls("POST", fx.SAVE_TEMPLATE_PATH)), 1)

    def test_create_refuses_unknown_or_duplicate_baseline_before_any_write(self):
        row = fx.TEMPLATES[0]
        for baseline in (None, {}, False, [None], [row, row], [row, {**row, "id": 7}],
                         [row, {**row, "code": "different"}], [{**row, "id": True}]):
            with self.subTest(baseline=baseline):
                store = TemplateStore()
                routes = store.routes()
                routes[("GET", fx.TEMPLATES_PATH)] = (
                    lambda _, store=store, baseline=baseline: store.rows if store.posts else baseline
                )
                app, fake = make_app(self, routes)
                with self.assertRaises(ToolError):
                    workouts.create_workout(app, "New", PUSH[:1])
                self.assertEqual(fake.calls("POST", fx.SAVE_TEMPLATE_PATH), [])

    def test_create_attributes_by_new_code_and_id_not_the_highest_same_name_id(self):
        store = TemplateStore()
        original = {**store.rows[0], "name": "New"}
        store.rows = [original]
        store.next_id = 7
        routes = store.routes()

        def save(request):
            result = store.save(request)
            original["id"] = 9999  # concurrent edit reissued the old template ID
            store.rows.append({"id": 9998, "code": "different", "name": "Different"})
            return result

        routes[("POST", fx.SAVE_TEMPLATE_PATH)] = save
        app, fake = make_app(self, routes)
        got = workouts.create_workout(app, "New", PUSH[:1])
        self.assertEqual((got["id"], got["verified"]), (7, True))
        self.assertEqual(len(fake.calls("POST", fx.SAVE_TEMPLATE_PATH)), 1)

    def test_create_refuses_ambiguous_malformed_or_reused_identity_after_one_write(self):
        row = fx.TEMPLATES[0]
        added = {"id": 7, "code": "new", "name": "New"}
        for readback in (None, False, {}, [None], [{**row, "id": 7, "name": "New"}],
                         [{**added, "id": "9001"}], [row, added, added],
                         [row, added, {**added, "id": 8}], [row, added, {**added, "code": "another"}],
                         [row, added, {**added, "id": 8, "code": "another"}]):
            with self.subTest(readback=readback):
                store = TemplateStore()
                routes = store.routes()
                routes[("GET", fx.TEMPLATES_PATH)] = (
                    lambda _, store=store, readback=readback: readback if store.posts else [row]
                )
                app, fake = make_app(self, routes)
                with self.assertRaisesRegex(ToolError, "before retrying"):
                    workouts.create_workout(app, "New", PUSH[:1])
                self.assertEqual(len(fake.calls("POST", fx.SAVE_TEMPLATE_PATH)), 1)
                self.assertEqual(fake.calls("GET", fx.TEMPLATE_DETAIL_PATH), [])


class TestDeleteIdentity(unittest.TestCase):
    @staticmethod
    def incomplete_list_flags(count):
        complete = {"pageNo": 1, "totalPages": 1, "totalCount": count, "hasMore": False}
        for flag, other in (("complete", "isComplete"), ("isComplete", "complete")):
            for value in (False, 0, "false", None, 1, "true"):
                yield {**complete, flag: value, "pagination": {**complete, other: True}}
                yield {**complete, other: True, "pagination": {**complete, flag: value}}

    def test_partial_template_list_cannot_authorize_deletion(self):
        row = {"id": 7, "code": "42"}  # A missing row could have numeric ID 42.
        for status, headers in ((206, {"Content-Range": "items 0-0/2"}), (206, {}),
                                (200, {"Content-Range": "items 0-0/2"})):
            with self.subTest(status=status, headers=headers):
                partial = httpx2.Response(status, headers=headers, json={"code": 0, "data": [row]})
                snapshots = responses([partial, []])
                app, fake = make_app(self, {("GET", fx.TEMPLATES_PATH): snapshots,
                                            ("DELETE", fx.DELETE_TEMPLATE_PATH): True})
                try:
                    with self.assertRaisesRegex(ToolError, "workout template list"):
                        workouts.delete_workout(app, 42)
                finally:
                    self.assertEqual(fake.calls("DELETE", fx.DELETE_TEMPLATE_PATH), [])

    def test_partial_template_readback_cannot_confirm_deletion(self):
        row = {"id": 7, "code": "target"}
        partial = httpx2.Response(206, json={"code": 0, "data": []})
        snapshots = responses([[row], partial])
        app, fake = make_app(self, {("GET", fx.TEMPLATES_PATH): snapshots,
                                    ("DELETE", fx.DELETE_TEMPLATE_PATH): True})
        with self.assertRaisesRegex(ToolError, "before retrying"):
            workouts.delete_workout(app, "target")
        self.assertEqual(len(fake.calls("DELETE", fx.DELETE_TEMPLATE_PATH)), 1)
        self.assertEqual(len(fake.calls("GET", fx.TEMPLATES_PATH)), 2)

    def test_paginated_template_list_cannot_authorize_deletion(self):
        row = {"id": 7, "code": "42"}  # A missing row could have numeric ID 42.
        for metadata in (
            {"pageNo": 1, "totalPages": 2},
            {"pagination": {"pageNo": 1, "totalPages": 2}},
            {"pagination": {"pageNo": "2", "totalPages": "2", "hasMore": False}},
            {"pageNo": 2, "totalPages": 1},
            {"pagination": {"pageNo": 2}},
            {"totalPages": 0},
            {"totalPages": 1, "pagination": {"totalPages": 2}},
            {"totalPages": 2, "pagination": {"totalPages": 1}},
        ):
            with self.subTest(metadata=metadata):
                partial = httpx2.Response(200, json={"code": 0, "data": [row], **metadata})
                snapshots = responses([partial, []])
                app, fake = make_app(self, {("GET", fx.TEMPLATES_PATH): snapshots,
                                            ("DELETE", fx.DELETE_TEMPLATE_PATH): True})
                try:
                    with self.assertRaisesRegex(ToolError, "workout template list"):
                        workouts.delete_workout(app, 42)
                finally:
                    self.assertEqual([r.method for r in fake.requests], ["GET"])

    def test_incomplete_list_flags_cannot_authorize_deletion(self):
        row = {"id": 7, "code": "42"}  # A missing row could have numeric ID 42.
        for metadata in self.incomplete_list_flags(1):
            with self.subTest(metadata=metadata):
                partial = httpx2.Response(200, headers={"X-Total-Count": "1"},
                                          json={"code": 0, "data": [row], **metadata})
                snapshots = responses([partial, []])
                app, fake = make_app(self, {("GET", fx.TEMPLATES_PATH): snapshots,
                                            ("DELETE", fx.DELETE_TEMPLATE_PATH): True})
                try:
                    with self.assertRaisesRegex(ToolError, "workout template list"):
                        workouts.delete_workout(app, 42)
                finally:
                    self.assertEqual(fake.calls("DELETE", fx.DELETE_TEMPLATE_PATH), [])

    def test_explicit_partial_metadata_cannot_confirm_deletion(self):
        row = {"id": 7, "code": "target"}
        for headers, metadata in (
            ({"Link": '</templates?pageNo=2>; rel="next"'}, {}),
            ({"X-Total-Count": "1"}, {}),
            ({}, {"partial": True}),
            ({}, {"hasMore": True}),
            ({}, {"total": 1}),
            ({}, {"pagination": {"totalCount": 1}}),
            ({}, {"pagination": {"nextPage": 2}}),
            ({}, {"pageNo": 1, "totalPages": 2}),
            ({}, {"pagination": {"pageNo": 2, "totalPages": 2, "hasNext": False}}),
            ({}, {"totalPages": 0, "pagination": {"totalPages": 1}}),
            *(({"X-Total-Count": "0"}, metadata) for metadata in self.incomplete_list_flags(0)),
        ):
            with self.subTest(headers=headers, metadata=metadata):
                partial = httpx2.Response(200, headers=headers, json={"code": 0, "data": [], **metadata})
                snapshots = responses([[row], partial])
                app, fake = make_app(self, {("GET", fx.TEMPLATES_PATH): snapshots,
                                            ("DELETE", fx.DELETE_TEMPLATE_PATH): True})
                with self.assertRaisesRegex(ToolError, "before retrying"):
                    workouts.delete_workout(app, "target")
                self.assertEqual([r.method for r in fake.requests], ["GET", "DELETE", "GET"])

    def test_complete_metadata_does_not_block_deletion(self):
        row = {"id": 7, "code": "42"}
        snapshots = responses([
            httpx2.Response(200, headers={"X-Total-Count": "1"}, json={
                "code": 0, "data": [row], "complete": True,
                "pagination": {"totalCount": 1, "nextPage": None, "pageNo": "1", "totalPages": "1",
                               "isComplete": True},
            }),
            httpx2.Response(200, json={
                "code": 0, "data": [], "total": 0, "partial": False, "hasMore": False,
                "pageNo": 1, "totalPages": 0, "pagination": {"totalPages": "0", "complete": True},
            }),
        ])
        app, fake = make_app(self, {("GET", fx.TEMPLATES_PATH): snapshots,
                                    ("DELETE", fx.DELETE_TEMPLATE_PATH): True})
        self.assertTrue(workouts.delete_workout(app, 42)["deleted"])
        request, = fake.calls("DELETE", fx.DELETE_TEMPLATE_PATH)
        self.assertEqual(request.url.params["ids"], "7")

    def test_error_envelope_with_empty_readback_is_not_proof_of_deletion(self):
        row = {"id": 7, "code": "target"}
        invalid = httpx2.Response(200, json={"code": 0, "success": False, "data": []})
        snapshots = responses([[row], invalid])
        app, fake = make_app(self, {("GET", fx.TEMPLATES_PATH): snapshots,
                                    ("DELETE", fx.DELETE_TEMPLATE_PATH): True})
        with self.assertRaisesRegex(ToolError, "before retrying"):
            workouts.delete_workout(app, "target")
        self.assertEqual(len(fake.calls("DELETE", fx.DELETE_TEMPLATE_PATH)), 1)

    def test_delete_is_not_confirmed_if_either_identity_remains_or_readback_is_invalid(self):
        row = {"id": 7, "code": "target"}
        for readback in ([row], [{"id": 42, "code": "target"}], [{"id": "7", "code": "other"}],
                         None, False, {}, [None], [{"id": 42.0, "code": "other"}]):
            with self.subTest(readback=readback):
                snapshots = responses([[row], readback])
                app, fake = make_app(self, {("GET", fx.TEMPLATES_PATH): snapshots,
                                            ("DELETE", fx.DELETE_TEMPLATE_PATH): True})
                with self.assertRaisesRegex(ToolError, "before retrying"):
                    workouts.delete_workout(app, "target")
                self.assertEqual(len(fake.calls("DELETE", fx.DELETE_TEMPLATE_PATH)), 1)
                self.assertEqual(len(fake.calls("GET", fx.TEMPLATES_PATH)), 2)

    def test_delete_does_not_report_success_after_negative_response(self):
        for negative in (False, 0, api_error(7, "Rejected"), api_error(0, "Rejected", status=409)):
            with self.subTest(negative=negative):
                snapshots = responses([[{"id": 7, "code": "target"}], []])
                app, fake = make_app(self, {("GET", fx.TEMPLATES_PATH): snapshots,
                                            ("DELETE", fx.DELETE_TEMPLATE_PATH): negative})
                with self.assertRaisesRegex(ToolError, "before retrying"):
                    workouts.delete_workout(app, "target")
                self.assertEqual(len(fake.calls("DELETE", fx.DELETE_TEMPLATE_PATH)), 1)


class TestTemplateWriteAuth(unittest.TestCase):
    def test_auth_recovery_cannot_switch_identity_scope_before_or_after_delete(self):
        for change in ({"user_id": "2002"}, {"device_type": 2}, {"unit": "kg"}, {"region": "EU"}):
            for after_write in (False, True):
                with self.subTest(change=change, after_write=after_write):
                    self._check_scope_change(change, after_write)

    def _check_scope_change(self, change, after_write):
        row = {"id": 7, "code": "target"}
        def templates(request):
            if request.headers["Token"] != CREDS.token:
                return [] if after_write else [row]
            if after_write and not fake.calls("DELETE", fx.DELETE_TEMPLATE_PATH):
                return [row]
            save_credentials(replace(CREDS, token="synthetic-other-scope", **change), app.home)
            return api_error(91, "Expired")

        app, fake = make_app(self, {("GET", fx.TEMPLATES_PATH): templates,
                                    ("DELETE", fx.DELETE_TEMPLATE_PATH): True})
        with self.assertRaises((ToolError, AuthExpired)) as caught:
            workouts.delete_workout(app, "target")
        if after_write:
            self.assertIn("before retrying", str(caught.exception))
        self.assertEqual(len(fake.calls("DELETE", fx.DELETE_TEMPLATE_PATH)), int(after_write))
        self.assertTrue(all(r.headers["Token"] == CREDS.token for r in fake.requests))

    def test_same_scope_token_rotation_can_recover_the_read_but_not_repeat_the_write(self):
        def templates(request):
            if request.headers["Token"] == CREDS.token:
                save_credentials(replace(CREDS, token="synthetic-refresh"), app.home)
                return api_error(91, "Expired")
            return [] if fake.calls("DELETE", fx.DELETE_TEMPLATE_PATH) else [{"id": 7, "code": "target"}]

        app, fake = make_app(self, {("GET", fx.TEMPLATES_PATH): templates, ("DELETE", fx.DELETE_TEMPLATE_PATH): True})
        self.assertTrue(workouts.delete_workout(app, "target")["deleted"])
        request, = fake.calls("DELETE", fx.DELETE_TEMPLATE_PATH)
        self.assertEqual(request.headers["Token"], "synthetic-refresh")

    def test_partial_readback_after_same_scope_token_rotation_is_not_success(self):
        for auth_code in (90, 91):
            with self.subTest(auth_code=auth_code):
                self._check_partial_readback(auth_code)

    def _check_partial_readback(self, auth_code):
        def templates(request):
            if not fake.calls("DELETE", fx.DELETE_TEMPLATE_PATH):
                return [{"id": 7, "code": "target"}]
            if request.headers["Token"] == CREDS.token:
                save_credentials(replace(CREDS, token="synthetic-refresh"), app.home)
                return api_error(auth_code, "Renew session")
            return httpx2.Response(206, json={"code": 0, "data": []})

        app, fake = make_app(self, {("GET", fx.TEMPLATES_PATH): templates,
                                    ("DELETE", fx.DELETE_TEMPLATE_PATH): True})
        with self.assertRaisesRegex(ToolError, "before retrying"):
            workouts.delete_workout(app, "target")
        self.assertEqual(len(fake.calls("DELETE", fx.DELETE_TEMPLATE_PATH)), 1)
        self.assertEqual([r.headers["Token"] for r in fake.calls("GET", fx.TEMPLATES_PATH)],
                         [CREDS.token, CREDS.token, "synthetic-refresh"])

    def test_redirect_or_transport_failure_does_not_send_another_write(self):
        def transport_failure(request):
            raise httpx2.ReadError("Synthetic lost response", request=request)

        for answer in (httpx2.Response(307, headers={"Location": fx.DELETE_TEMPLATE_PATH}),
                       httpx2.Response(308, headers={"Location": fx.DELETE_TEMPLATE_PATH}), transport_failure):
            with self.subTest(answer=answer):
                app, fake = make_app(self, {("GET", fx.TEMPLATES_PATH): [{"id": 7, "code": "target"}],
                                            ("DELETE", fx.DELETE_TEMPLATE_PATH): answer})
                with self.assertRaisesRegex(ToolError, "before retrying"):
                    workouts.delete_workout(app, "target")
                self.assertEqual(len(fake.calls("DELETE", fx.DELETE_TEMPLATE_PATH)), 1)

    def test_api_does_not_replay_template_writes_after_auth_failure(self):
        actions = {("POST", fx.SAVE_TEMPLATE_PATH): lambda api: api.save_template({"name": "New"}),
                   ("DELETE", fx.DELETE_TEMPLATE_PATH): lambda api: api.delete_template(7),
                   ("POST", fx.RESERVE_PATH): lambda api: api.reserve(DATE, "target", 1)}
        disk = replace(CREDS, token="synthetic-rotated-token")
        for error in (api_error(91, "Expired"), api_error(90, "Displaced"), api_error(0, "Expired", status=401)):
            for (method, path), action in actions.items():
                with self.subTest(method=method, path=path, error=error.json()):
                    def respond(request, error=error):
                        if request.headers["Token"] == CREDS.token:
                            return error
                        return True

                    app, fake = make_app(self, {(method, path): respond})
                    api = app.api
                    save_credentials(disk, app.home)  # triggers real auth replay unless the write opts out
                    with self.assertRaises(AuthExpired):
                        action(api)
                    self.assertEqual([r.headers["Token"] for r in fake.calls(method, path)], [CREDS.token])


class TestCustomReservations(unittest.TestCase):
    row = {"id": 7, "code": "42", "name": "Pull Day"}
    booking = {"type": 3, "templateId": "7", "code": "42", "isReservation": True, "isFinish": 0}

    def app_with_calendar(self, readback, accepted=True):
        return make_app(self, {("GET", fx.TEMPLATES_PATH): [self.row], ("POST", fx.RESERVE_PATH): accepted,
                               ("GET", MONTH_PATH): readback})

    def test_partial_calendar_readback_cannot_confirm_a_change(self):
        for add, days in ((False, []), (True, [{"date": DATE, "trainingPlanList": [self.booking]}])):
            with self.subTest(add=add):
                partial = httpx2.Response(206, json={"code": 0, "data": days})
                app, fake = self.app_with_calendar(partial)
                with self.assertRaisesRegex(ToolError, "before retrying"):
                    calendar.schedule_workout(app, DATE, "42", add=add)
                self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), 1)
                self.assertEqual(len(fake.calls("GET", MONTH_PATH)), 1)

    def test_legacy_template_booking_with_id_and_code_but_no_type(self):
        entry = {k: v for k, v in self.booking.items() if k != "type"}
        app, fake = self.app_with_calendar([{"date": DATE, "trainingPlanList": [entry]}])
        self.assertTrue(calendar.schedule_workout(app, DATE, "42")["scheduled"])
        self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), 1)

    def test_day_flag_and_duplicate_target_rows_cannot_contradict_verified_booking_state(self):
        for add, flag, entries in (
            (True, False, [self.booking]), (False, True, []),
            (True, True, [self.booking, {**self.booking, "isReservation": False}]),
        ):
            with self.subTest(add=add, flag=flag, entries=entries):
                app, fake = self.app_with_calendar([
                    {"date": DATE, "isReservationDay": flag, "trainingPlanList": entries},
                ])
                with self.assertRaisesRegex(ToolError, "before retrying"):
                    calendar.schedule_workout(app, DATE, "42", add=add)
                self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), 1)

    def test_completed_entry_cannot_hide_a_course_template_conflict(self):
        for fields in ({"type": 1, "courseId": 99}, {"type": 3, "courseReservationId": 99}):
            with self.subTest(fields=fields):
                entry = {**self.booking, "isFinish": True, **fields}
                app, fake = self.app_with_calendar([{"date": DATE, "trainingPlanList": [entry]}])
                with self.assertRaisesRegex(ToolError, "before retrying"):
                    calendar.unschedule_workout(app, DATE, "42")
                self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), 1)

    def test_unrecognized_success_envelopes_do_not_confirm_unschedule(self):
        for body in ({}, {"success": False}, {"data": True}, {"code": False}, {"code": 0, "success": False}):
            with self.subTest(body=body):
                app, fake = self.app_with_calendar([], httpx2.Response(200, json=body))
                with self.assertRaisesRegex(ToolError, "before retrying"):
                    calendar.unschedule_workout(app, DATE, "42")
                self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), 1)
                self.assertFalse(fake.calls("GET", MONTH_PATH))

    def test_booking_matches_either_identity_when_the_other_is_absent(self):
        for omitted in (None, "templateId", "code"):
            with self.subTest(omitted=omitted):
                entry = {key: value for key, value in self.booking.items() if key != omitted}
                app, fake = self.app_with_calendar([{"date": DATE, "trainingPlanList": [entry]}])
                self.assertEqual(calendar.schedule_workout(app, DATE, " 7 "),
                                 {"scheduled": True, "date": DATE, "code": "42", "name": "Pull Day"})
                self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), 1)
                readback, = fake.calls("GET", MONTH_PATH)
                self.assertEqual(readback.url.params["date"], DATE[:7])
                self.assertLess(fake.requests.index(fake.calls("POST", fx.RESERVE_PATH)[0]),
                                fake.requests.index(readback))

    def test_booking_does_not_count_completed_unreserved_or_official_rows(self):
        for entries in ([], [{**self.booking, "isFinish": 1}], [{**self.booking, "isReservation": False}],
                        [{**self.booking, "type": 1, "templateId": 0, "courseId": 7}],
                        [{"type": 3, "templateId": 22, "code": "other", "isReservation": True}]):
            with self.subTest(entries=entries):
                app, fake = self.app_with_calendar([{"date": DATE, "trainingPlanList": entries}])
                with self.assertRaisesRegex(ToolError, "before retrying"):
                    calendar.schedule_workout(app, DATE, 42)
                self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), 1)

    def test_removal_preserves_response_and_ignores_completed_and_official_rows(self):
        entries = [{**self.booking, "isFinish": 1},
                   {"type": 1, "code": self.row["code"], "isReservation": True, "courseId": 7}]
        app, fake = self.app_with_calendar([{"date": DATE, "trainingPlanList": entries}])
        self.assertEqual(calendar.unschedule_workout(app, DATE, "42"),
                         {"unscheduled": True, "date": DATE, "code": "42", "name": "Pull Day"})
        self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), 1)
        self.assertEqual(len(fake.calls("GET", MONTH_PATH)), 1)

    def test_removal_does_not_succeed_while_either_identity_is_still_booked(self):
        for omitted in (None, "templateId", "code"):
            with self.subTest(omitted=omitted):
                entry = {key: value for key, value in self.booking.items() if key != omitted}
                app, fake = self.app_with_calendar([{"date": DATE, "trainingPlanList": [entry]}])
                with self.assertRaisesRegex(ToolError, "before retrying"):
                    calendar.schedule_workout(app, DATE, "42", add=False)
                self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), 1)

    def test_malformed_calendar_cannot_confirm_booking_or_removal(self):
        day = {"date": DATE, "trainingPlanList": [self.booking]}
        invalid_entries = [None, {}, self.booking, [None], [self.booking, self.booking]]
        invalid_entries += [[{**self.booking, **bad}] for bad in (
            {"templateId": "07"}, {"templateId": 7.0}, {"templateId": None}, {"code": None},
            {"templateId": 8}, {"code": "another"}, {"isReservation": "false"}, {"type": "3"},
            {"isFinish": "0"}, {"type": 1}, {"type": 3, "courseReservationId": 42},
        )]
        invalid_entries.extend([[{k: v for k, v in self.booking.items() if k not in fields}]
                                for fields in (("isReservation",), ("type", "templateId"))])
        invalid_calendars = [None, False, {}, [{}], [{"date": DATE}], [day, day],
                             [{**day, "date": "2026-08-31"}],
                             *([{**day, "trainingPlanList": entries}] for entries in invalid_entries)]
        for readback in invalid_calendars:
            for add in (True, False):
                with self.subTest(readback=readback, add=add):
                    app, fake = self.app_with_calendar(readback)
                    with self.assertRaisesRegex(ToolError, "before retrying"):
                        calendar.schedule_workout(app, DATE, "42", add=add)
                    self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), 1)

    def test_negative_reservation_reply_does_not_turn_into_claimed_success(self):
        for accepted in (False, api_error(0, "Rejected", status=409)):
            with self.subTest(accepted=accepted):
                app, fake = self.app_with_calendar([], accepted=accepted)
                with self.assertRaisesRegex(ToolError, "before retrying"):
                    calendar.unschedule_workout(app, DATE, "42")
                self.assertEqual(len(fake.calls("POST", fx.RESERVE_PATH)), 1)
