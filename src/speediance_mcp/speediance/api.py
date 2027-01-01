"""Typed wrappers over the Speediance endpoints this server uses."""

from __future__ import annotations

import datetime as dt
import json
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from ..library import exercise_group_id
from ..models import JsonObject
from .client import (
    DEFAULT_LANGUAGE,
    NotFound,
    Query,
    Rejected,
    SnapshotTooLarge,
    SpeedianceClient,
    SpeedianceError,
    WrongNamespace,
    resolve_language,
)
from .course_report import COURSE_DETAIL, bind_course, checked_sets, course_day, is_program
from .routes import FREE_INTERVALS_ROUTE, SUMMARY_ROUTES, detail_path, routes_to_try
from .writes import wire_body

HISTORY_START = "2020-01-01"
HISTORY_TTL = 600.0
LIBRARY_TTL = 24 * 3600.0
LIBRARY_BATCH = 50
STATS_PAGE = 50
TEMPLATE_PAGE = 100
PROGRAM_PAGE = 200
COURSE_PAGE = 100
CATALOG_MAX_PAGES = 100
COURSE_PLAN_ROUTE = "/api/app/v2/course/info/{course_id}"
AI_PLAN_ROUTE = "/api/app/aiCourse/info/{course_id}"
PLAN_MISSING_CODE = 100026
AI_CALENDAR_TYPE = 4
PLAN_CALENDAR_TYPES = (1, 2, AI_CALENDAR_TYPE)


class SessionNotFound(SpeedianceError):
    """The training id is not in this account's history."""


class CatalogPageError(SpeedianceError):
    """The catalog cannot be paged reliably."""


class PlanNotFound(SpeedianceError):
    """The requested course prescription is unavailable."""


class InvalidCoursePlan(SpeedianceError):
    """The response is not a prescription for the requested course."""


class InvalidTemplateList(SpeedianceError):
    """The response cannot be used as a workout template inventory."""


def _object(data: object) -> JsonObject:
    """The service uses null for an absent result. An unexpected shape is an error."""
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise SpeedianceError("Expected an object from Speediance.")
    return data


def _rows(data: object) -> list[JsonObject]:
    if data is None:
        return []
    if not isinstance(data, list):
        raise SpeedianceError("Expected a list from Speediance.")
    return [row for row in data if isinstance(row, dict)]


class SpeedianceAPI:
    def __init__(self, client: SpeedianceClient, cache_dir: Path, *,
                 today: Callable[[], dt.date] | None = None, clock: Callable[[], float] = time.time) -> None:
        self.client = client
        self.cache_dir = Path(cache_dir)
        self._today = today or dt.date.today
        self._clock = clock
        self._history_cache: tuple[float, dict[int, JsonObject]] | None = None
        self._accessories: dict[str, list[JsonObject]] = {}
        self._lock = threading.Lock()
        self._library_lock = threading.Lock()

    @property
    def unit(self) -> str:
        return self.client.template_settings[1]

    @property
    def device_type(self) -> int:
        return self.client.template_settings[0]

    def today(self) -> dt.date:
        return self._today()

    # --- account and history -------------------------------------------------
    def profile(self) -> JsonObject:
        return _object(self.client.get("/api/app/userinfo/info"))

    def history(self, start: str, end: str) -> list[JsonObject]:
        data = self.client.get("/api/mobile/v2/report/userTrainingDataRecord",
                               params={"startDate": start, "endDate": end})
        rows = _rows(data)
        if data and not rows:
            raise SpeedianceError("Speediance returned unusable training history: no record objects.")
        return rows

    def history_index(self, refresh: bool = False) -> dict[int, JsonObject]:
        with self._lock:
            cached = self._history_cache
        if not refresh and cached and self._clock() - cached[0] < HISTORY_TTL:
            return cached[1]
        rows = self.history(HISTORY_START, self.today().isoformat())
        index: dict[int, JsonObject] = {}
        for row in rows:
            if not row.get("trainingId"):
                continue
            tid = int(row["trainingId"])
            if tid in index and (is_program(row) or is_program(index[tid]) or index[tid].get("_ambiguousCourse")):
                index[tid] = {"trainingId": tid, "_ambiguousCourse": True}
            else:
                index[tid] = row
        with self._lock:
            self._history_cache = (self._clock(), index)
        return index

    def find_session(self, training_id: int | str) -> JsonObject:
        """The history record for an id — which also proves this account owns the session."""
        tid = int(training_id)
        record = self.history_index().get(tid) or self.history_index(refresh=True).get(tid)
        if record is None:
            raise SessionNotFound(f"Session {tid} isn't in this account's training history.")
        if record.get("_ambiguousCourse"):
            raise SpeedianceError("Ambiguous course history identifier.")
        return record

    def session_payload(self, record: JsonObject) -> tuple[str, object]:
        if record.get("_ambiguousCourse"):
            raise SpeedianceError("Ambiguous course history identifier.")
        tid = int(record["trainingId"])
        if is_program(record):
            day = course_day(record)
            course = bind_course(record, self.calendar(day.strftime("%Y-%m"), require_list=True))
            data = self.client.request("GET", detail_path(COURSE_DETAIL, tid), response_check="list")
            return COURSE_DETAIL, checked_sets(data, tid, course)
        candidates = routes_to_try(record.get("type"))
        for route in candidates:
            try:
                data = self.client.get(detail_path(route, tid))
            except (WrongNamespace, NotFound):
                continue
            if data:
                return route, data
        return candidates[0], None

    def session_summary(self, route: str, training_id: int | str) -> JsonObject:
        summary_route = SUMMARY_ROUTES.get(route)
        if not summary_route:
            return {}
        try:
            return _object(self.client.get(detail_path(summary_route, training_id)))
        except (WrongNamespace, NotFound, Rejected):
            return {}

    def free_intervals(self, training_id: int | str) -> list[JsonObject]:
        try:
            data = self.client.get(detail_path(FREE_INTERVALS_ROUTE, training_id))
        except (WrongNamespace, NotFound, Rejected):
            return []
        return _rows(data) if isinstance(data, list) else []

    def heart_rate(self, uuid: str) -> object:
        return self.client.get("/api/app/watchMsg/getHeartRateGraph", params={"uuid": uuid})

    def rowing_graph(self, uuid: str) -> object:
        """Per-point rowing/ski telemetry, keyed on the session UUID. The numeric
        trainingId is accepted by the route but answers null, so pass the uuid."""
        try:
            return self.client.get(f"/api/app/boatingSkiDataGraph/{uuid}")
        except (WrongNamespace, NotFound, Rejected):
            return None

    def range_stats(self, start: str, end: str) -> JsonObject:
        data = self.client.get("/api/mobile/v2/report/userTrainingDataStat",
                               params={"startDate": start, "endDate": end})
        return _object(data)

    def calendar(self, month: str, *, require_list: bool = False) -> list[JsonObject]:
        data = self.client.request("GET", "/api/app/v5/trainingCalendar/monthNew",
                                   params={"date": month, "selectedDeviceType": self.device_type},
                                   response_check="list" if require_list else None)
        if require_list and (not isinstance(data, list) or not all(isinstance(day, dict) for day in data)):
            raise SpeedianceError("Speediance returned an invalid calendar.")
        return _rows(data)

    def exercise_stats(self, group_id: int | str, max_weeks: int = 50) -> list[JsonObject]:
        """Per-movement stat rows. NOTE: each row is a WEEK, not a day or a session —
        `dayStr` is always the Monday of a Sunday-to-Saturday week, so its totalCapacity
        is that week's volume. Verified live 2026-09-29. There is no daily variant."""
        out: list[JsonObject] = []
        page = 1
        while len(out) < max_weeks:
            data = self.client.get("/api/app/actionLibraryGroup/userActionStatPage",
                                   params={"id": int(group_id), "pageNo": page, "pageSize": STATS_PAGE})
            rows = _rows(data)
            out.extend(rows)
            if not isinstance(data, list) or len(data) < STATS_PAGE:
                break
            if not rows:
                raise SpeedianceError("Speediance returned a full page of unusable exercise statistics.")
            page += 1
        return out[:max_weeks]

    # --- opt-in recovery and health -------------------------------------------
    def _health_get(self, path: str, params: Query | None = None) -> object:
        return self.client.request("GET", path, params=params, allow_password_relogin=False)

    def training_load(self, start: str, end: str) -> list[JsonObject]:
        data = self._health_get("/api/mobile/userHealth/trainingLoad/dateRange",
                                {"startDate": start, "endDate": end})
        rows = _rows(data)
        if data and not rows:
            raise SpeedianceError("Speediance returned no usable training load records.")
        return rows

    def strength_score(self) -> JsonObject:
        return _object(self._health_get("/api/app/strengthScore/summary"))

    def physical_condition(self, date: str) -> JsonObject:
        return _object(self._health_get("/api/mobile/userHealth/physicalCondition/detailByDate", {"dateStr": date}))

    def sleep(self, date: str) -> JsonObject:
        """The night that ended on date."""
        return _object(self._health_get("/api/mobile/userHealth/sleep", {"dateStr": date}))

    def sleep_standard(self) -> JsonObject:
        return _object(self._health_get("/api/mobile/userHealth/sleepStandard"))

    def wellness_full_day(self) -> JsonObject:
        return _object(self._health_get("/api/mobile/userHealth/monitor/detail"))

    def wellness_overnight(self) -> JsonObject:
        return _object(self._health_get("/api/mobile/userHealth/monitor/index"))

    def muscle_fatigue(self) -> list[JsonObject]:
        return _rows(self._health_get("/api/app/userDataStat/trainingMuscleDetail"))

    def part_fatigue(self) -> list[JsonObject]:
        return _rows(self._health_get("/api/app/userDataStat/trainingPartFatigueInfo"))

    def body_metrics(self) -> JsonObject:
        return _object(self._health_get("/api/mobile/userHealth/newIndex/healthData"))

    def health_scores(self) -> JsonObject:
        return _object(self._health_get("/api/mobile/userHealth/newIndex/healthScore"))

    def home_indicators(self) -> JsonObject:
        return _object(self._health_get("/api/mobile/homePageInfo/topIndicatorVal"))

    # --- templates and calendar ----------------------------------------------
    def templates(self, *, require_list: bool = False) -> list[JsonObject]:
        # The unpaged endpoint reports total=0 even with rows. Request a counted page
        # whenever a selection or readback depends on having the whole inventory.
        def page(size: int) -> object:
            return self.client.request("GET", "/api/app/v4/customTrainingTemplate/appPage",
                                       params={"pageNo": 1, "pageSize": size, "deviceTypes": self.device_type},
                                       response_check="list" if require_list else None)

        try:
            data = page(TEMPLATE_PAGE if require_list else -1)
        except SnapshotTooLarge as exc:
            # Never combine pages across concurrent edits. Allow one larger read from the start.
            data = page(exc.total)
            if not isinstance(data, list) or len(data) != exc.total:
                raise InvalidTemplateList("Speediance returned an incomplete workout template list.") from exc
        if data is None and not require_list:
            return []
        if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
            raise InvalidTemplateList("Speediance returned an invalid workout template list.")
        return data

    def template(self, code: str) -> JsonObject | None:
        data = self.client.request("GET", "/api/app/v3/customTrainingTemplate/detailByCode",
                                   params={"code": code}, response_check="detail")
        return data if isinstance(data, dict) else None

    def _template_write(
        self, method: str, path: str, *, params: Query | None = None, json: object = None,
    ) -> object:
        data = self.client.request(method, path, params=params, json=json, response_check="write")
        if (data is not None and not data) or (isinstance(data, dict) and data.get("success", True) is not True):
            raise SpeedianceError("Speediance did not accept the template change.")
        return data

    def save_template(self, body: JsonObject) -> object:
        """Save a build_template body, which is in the display unit; wire_body converts it."""
        return self._template_write("POST", "/api/app/v2/customTrainingTemplate", json=wire_body(body, self.unit))

    def delete_template(self, template_id: int | str) -> None:
        self._template_write("DELETE", "/api/app/customTrainingTemplate", params={"ids": int(template_id)})

    def reserve(self, date: str, code: str, status: int) -> object:
        return self._template_write("POST", "/api/app/templateReservation", json={
            "status": int(status), "deviceType": self.device_type, "thatDay": date, "templateCode": code})

    def reserve_course(self, date: str, code: str, status: int) -> object:
        return self.client.post("/api/app/courseReservation", {
            "status": status, "deviceType": self.device_type, "thatDay": date, "courseCode": code})

    # --- exercise library ----------------------------------------------------
    def accessories(self, *, language: str | None = None) -> list[JsonObject]:
        language = self.client.language if language is None else resolve_language(language)
        if language not in self._accessories:
            data = self.client.get("/api/app/accessories/list", language=language)
            if data is not None and not isinstance(data, list):
                raise SpeedianceError("Speediance returned an invalid accessories catalog.")
            self._accessories[language] = [row for row in data or [] if isinstance(row, dict)]
        return self._accessories[language]

    def exercise(self, group_id: int | str) -> JsonObject:
        return _object(self.client.get(f"/api/app/actionLibraryGroup/{int(group_id)}", params={"isDisplay": 1}))

    def exercise_batch(self, ids: Iterable[int], *, language: str | None = None) -> list[JsonObject]:
        rows = self.client.get("/api/app/actionLibraryGroup/list", params=[("ids", int(i)) for i in ids],
                               language=language)
        return _rows(rows)

    def library(self, force: bool = False, *, language: str | None = None) -> list[JsonObject]:
        """The raw exercise catalog, cached on disk for 24 hours (~1,000 movements)."""
        language = self.client.language if language is None else resolve_language(language)
        # Keep the existing English cache; pin the language for every page even after a credential reload.
        suffix = "" if language == DEFAULT_LANGUAGE else f"-{language}"
        device = self.device_type
        path = self.cache_dir / f"library-{self.client.region}-{device}{suffix}.json"
        if not force:
            cached = self._cached_library(path)
            if cached is not None:
                return cached
        with self._library_lock:
            # Concurrent cold callers wait here and reuse the first caller's download.
            if not force:
                cached = self._cached_library(path)
                if cached is not None:
                    return cached
            items = self._fetch_library(device, language)
            try:
                path.write_text(json.dumps({"fetched_at": self._clock(), "items": items}), encoding="utf-8")
            except OSError:
                pass
            return items

    def _cached_library(self, path: Path) -> list[JsonObject] | None:
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            if self._clock() - float(cached["fetched_at"]) < LIBRARY_TTL:
                items = cached["items"]
                if isinstance(items, list) and all(isinstance(item, dict) for item in items):
                    return items
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def _fetch_library(self, device: int, language: str) -> list[JsonObject]:
        tabs = _rows(self.client.get("/api/app/actionLibraryTab/list", params={"deviceType": device}, language=language))
        order: list[int] = []
        tab_of: dict[int, str] = {}
        for tab in tabs:
            groups = _rows(self.client.get("/api/app/actionLibraryGroup/trainingPartGroup",
                                     params={"tabId": tab["id"], "deviceTypeList": device}, language=language))
            for group in groups:
                for action in group.get("actionLibraryGroupList") or []:
                    gid = exercise_group_id(action.get("id")) if isinstance(action, dict) else None
                    if gid is not None and gid not in tab_of:
                        tab_of[gid] = tab.get("name", "")
                        order.append(gid)
        items: list[JsonObject] = []
        for start in range(0, len(order), LIBRARY_BATCH):
            for raw in self.exercise_batch(order[start:start + LIBRARY_BATCH], language=language):
                gid = exercise_group_id(raw.get("id"))
                raw.setdefault("tabName", tab_of.get(gid, "") if gid is not None else "")
                items.append(raw)
        return items

    # --- programs --------------------------------------------------------------
    def programs(self) -> list[JsonObject]:
        return self._catalog("/api/mobile/exclusivePlan/page", PROGRAM_PAGE)

    def courses(self) -> list[JsonObject]:
        # The course endpoint expects the plural spelling; larger page sizes can fail.
        return self._catalog("/api/app/v2/course/page", COURSE_PAGE, deviceTypes=self.device_type)

    def _catalog(self, path: str, size: int, **params: int) -> list[JsonObject]:
        rows: list[JsonObject] = []
        seen: set[int] = set()
        for page in range(1, CATALOG_MAX_PAGES + 1):
            data = self._catalog_get(path, {"pageNo": page, "pageSize": size, **params})
            if data is None or data == []:
                return rows
            if not isinstance(data, list) or len(data) > size:
                raise CatalogPageError("Speediance returned an invalid catalog page.")
            for row in data:
                if not isinstance(row, dict):
                    continue
                handle = row.get("id")
                if type(handle) is not int or handle <= 0:
                    continue  # An unopenable row is not a result or a separate version.
                if handle in seen:
                    raise CatalogPageError("Speediance repeated a catalog entry; cannot continue reliably.")
                seen.add(handle)
                rows.append(row)
            if len(data) < size:
                return rows
        raise CatalogPageError("Speediance catalog page limit reached; cannot return a complete count.")

    def program(self, program_id: int | str) -> JsonObject:
        return _object(self._catalog_get(f"/api/app/exclusivePlan/{int(program_id)}"))

    def _catalog_get(self, path: str, params: Query | None = None) -> object:
        # A read-only catalog call must not implicitly POST a password re-login.
        return self.client.request("GET", path, params=params, allow_password_relogin=False)

    def course_plan(self, course_id: int) -> JsonObject:
        return self._get_course_plan(course_id, ai=False)

    def calendar_course_plan(self, course_id: int, calendar_type: int) -> tuple[str, JsonObject]:
        """Try the explicitly requested route first; only 100026 permits the other route."""
        ai = calendar_type == AI_CALENDAR_TYPE
        try:
            data = self._get_course_plan(course_id, ai=ai, retry_missing_resource=True)
        except Rejected as exc:
            if exc.status_code != 200 or str(exc.code) != str(PLAN_MISSING_CODE):
                raise
            ai = not ai
            data = self._get_course_plan(course_id, ai=ai)
        return ("ai" if ai else "course"), data

    def _get_course_plan(self, course_id: int, *, ai: bool, retry_missing_resource: bool = False) -> JsonObject:
        if type(course_id) is not int or course_id <= 0:
            raise ValueError("course_id must be a positive integer from browse_programs.")
        route = AI_PLAN_ROUTE if ai else COURSE_PLAN_ROUTE
        try:
            data = self._catalog_get(route.format(course_id=course_id), {"weightConfig": 1})
        except NotFound as exc:
            raise PlanNotFound() from exc
        except Rejected as exc:
            if not retry_missing_resource and str(exc.code) == str(PLAN_MISSING_CODE):
                raise PlanNotFound() from exc
            raise
        if data is None or data == {}:
            raise PlanNotFound()
        if (not isinstance(data, dict) or type(data.get("id")) is not int
                or data["id"] != course_id or data.get("isAICourse") not in (None, ai)):
            raise InvalidCoursePlan(f"Speediance did not return the requested {'AI plan' if ai else 'official course'}.")
        return data

    def course_exercise_groups(self, ids: list[int]) -> list[JsonObject]:
        """Read only the exercise kinds needed for one prescription, without the library cache."""
        groups: list[JsonObject] = []
        for start in range(0, len(ids), LIBRARY_BATCH):
            params: Query = [("ids", gid) for gid in ids[start:start + LIBRARY_BATCH]]
            try:
                data = self._catalog_get("/api/app/actionLibraryGroup/list", params)
            except NotFound:
                continue  # No library metadata: retain an unlabelled count.
            if isinstance(data, list):
                groups.extend(row for row in data if isinstance(row, dict))
        return groups
