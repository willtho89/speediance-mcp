"""Typed wrappers over the Speediance endpoints this server uses."""

from __future__ import annotations

import datetime as dt
import json
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .client import (DEFAULT_LANGUAGE, NotFound, Rejected, SpeedianceClient, SpeedianceError,
                     WrongNamespace, resolve_language)
from .routes import FREE_INTERVALS_ROUTE, SUMMARY_ROUTES, detail_path, routes_to_try
from .writes import wire_body

HISTORY_START = "2020-01-01"
HISTORY_TTL = 600.0
LIBRARY_TTL = 24 * 3600.0
LIBRARY_BATCH = 50
STATS_PAGE = 50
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


class SpeedianceAPI:
    def __init__(self, client: SpeedianceClient, cache_dir: Path, *,
                 today: Callable[[], dt.date] | None = None, clock: Callable[[], float] = time.time):
        self.client = client
        self.cache_dir = Path(cache_dir)
        self._today = today or dt.date.today
        self._clock = clock
        self._history_cache: tuple[float, dict[int, dict]] | None = None
        self._accessories: dict[str, list[dict]] = {}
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
    def profile(self) -> dict:
        return self.client.get("/api/app/userinfo/info") or {}

    def history(self, start: str, end: str) -> list[dict]:
        rows = self.client.get("/api/mobile/v2/report/userTrainingDataRecord",
                               params={"startDate": start, "endDate": end}) or []
        return [r for r in rows if isinstance(r, dict)]

    def history_index(self, refresh: bool = False) -> dict[int, dict]:
        with self._lock:
            cached = self._history_cache
        if not refresh and cached and self._clock() - cached[0] < HISTORY_TTL:
            return cached[1]
        rows = self.history(HISTORY_START, self.today().isoformat())
        index = {int(r["trainingId"]): r for r in rows if r.get("trainingId")}
        with self._lock:
            self._history_cache = (self._clock(), index)
        return index

    def find_session(self, training_id) -> dict:
        """The history record for an id — which also proves this account owns the session."""
        tid = int(training_id)
        record = self.history_index().get(tid) or self.history_index(refresh=True).get(tid)
        if record is None:
            raise SessionNotFound(f"Session {tid} isn't in this account's training history.")
        return record

    def session_payload(self, record: dict) -> tuple[str, Any]:
        tid = int(record["trainingId"])
        candidates = routes_to_try(record.get("type"))
        for route in candidates:
            try:
                data = self.client.get(detail_path(route, tid))
            except (WrongNamespace, NotFound):
                continue
            if data:
                return route, data
        return candidates[0], None

    def session_summary(self, route: str, training_id) -> dict:
        summary_route = SUMMARY_ROUTES.get(route)
        if not summary_route:
            return {}
        try:
            return self.client.get(detail_path(summary_route, training_id)) or {}
        except (WrongNamespace, NotFound, Rejected):
            return {}

    def free_intervals(self, training_id) -> list:
        try:
            data = self.client.get(detail_path(FREE_INTERVALS_ROUTE, training_id))
        except (WrongNamespace, NotFound, Rejected):
            return []
        return data if isinstance(data, list) else []

    def heart_rate(self, uuid: str) -> Any:
        return self.client.get("/api/app/watchMsg/getHeartRateGraph", params={"uuid": uuid})

    def rowing_graph(self, uuid: str) -> Any:
        """Per-point rowing/ski telemetry, keyed on the session UUID. The numeric
        trainingId is accepted by the route but answers null, so pass the uuid."""
        try:
            return self.client.get(f"/api/app/boatingSkiDataGraph/{uuid}")
        except (WrongNamespace, NotFound, Rejected):
            return None

    def range_stats(self, start: str, end: str) -> dict:
        return self.client.get("/api/mobile/v2/report/userTrainingDataStat",
                               params={"startDate": start, "endDate": end}) or {}

    def calendar(self, month: str, *, require_list: bool = False, require_success_status: bool = False) -> list:
        data = self.client.request("GET", "/api/app/v5/trainingCalendar/monthNew",
                                   params={"date": month, "selectedDeviceType": self.device_type},
                                   require_success_status=require_success_status, require_complete_list=require_list)
        if require_list and not isinstance(data, list):
            raise SpeedianceError("Speediance returned an invalid calendar.")
        return data or []

    def exercise_stats(self, group_id, max_weeks: int = 50) -> list[dict]:
        """Per-movement stat rows. NOTE: each row is a WEEK, not a day or a session —
        `dayStr` is always the Monday of a Sunday-to-Saturday week, so its totalCapacity
        is that week's volume. Verified live 2026-09-29. There is no daily variant."""
        out: list[dict] = []
        page = 1
        while len(out) < max_weeks:
            rows = self.client.get("/api/app/actionLibraryGroup/userActionStatPage",
                                   params={"id": int(group_id), "pageNo": page, "pageSize": STATS_PAGE}) or []
            out.extend(r for r in rows if isinstance(r, dict))
            if len(rows) < STATS_PAGE:
                break
            page += 1
        return out[:max_weeks]

    # --- opt-in recovery and health -------------------------------------------
    def _health_get(self, path: str, params=None) -> Any:
        return self.client.request("GET", path, params=params, allow_password_relogin=False)

    def physical_condition(self, date: str) -> dict:
        return self._health_get("/api/mobile/userHealth/physicalCondition/detailByDate", {"dateStr": date}) or {}

    def sleep(self, date: str) -> dict:
        """The night that ended on date."""
        return self._health_get("/api/mobile/userHealth/sleep", {"dateStr": date}) or {}

    def sleep_standard(self) -> dict:
        return self._health_get("/api/mobile/userHealth/sleepStandard") or {}

    def wellness_full_day(self) -> dict:
        return self._health_get("/api/mobile/userHealth/monitor/detail") or {}

    def wellness_overnight(self) -> dict:
        return self._health_get("/api/mobile/userHealth/monitor/index") or {}

    def muscle_fatigue(self) -> list:
        return self._health_get("/api/app/userDataStat/trainingMuscleDetail") or []

    def part_fatigue(self) -> list:
        return self._health_get("/api/app/userDataStat/trainingPartFatigueInfo") or []

    def body_metrics(self) -> dict:
        return self._health_get("/api/mobile/userHealth/newIndex/healthData") or {}

    def health_scores(self) -> dict:
        return self._health_get("/api/mobile/userHealth/newIndex/healthScore") or {}

    def home_indicators(self) -> dict:
        return self._health_get("/api/mobile/homePageInfo/topIndicatorVal") or {}

    # --- templates and calendar ----------------------------------------------
    def templates(self, *, require_list: bool = False) -> list[dict]:
        data = self.client.request("GET", "/api/app/v4/customTrainingTemplate/appPage",
                                   params={"pageNo": 1, "pageSize": -1, "deviceTypes": self.device_type},
                                   require_complete_list=require_list)
        if require_list and not isinstance(data, list):
            raise SpeedianceError("Speediance returned an invalid workout template list.")
        return data or []

    def template(self, code: str, *, require_success_status: bool = False) -> dict | None:
        return self.client.request("GET", "/api/app/v3/customTrainingTemplate/detailByCode", params={"code": code},
                                   require_success_status=require_success_status, require_complete_detail=True)

    def _template_write(self, method: str, path: str, *, params=None, json=None) -> Any:
        # A fresh authentication token does not make re-sending a possibly applied write safe.
        data = self.client.request(method, path, params=params, json=json, _retry=False,
                                   require_success_status=True, require_write_ack=True)
        if (data is not None and not data) or (isinstance(data, dict) and data.get("success", True) is not True):
            raise SpeedianceError("Speediance did not accept the template change.")
        return data

    def save_template(self, body: dict) -> Any:
        """Save a build_template body, which is in the display unit; wire_body converts it."""
        return self._template_write("POST", "/api/app/v2/customTrainingTemplate", json=wire_body(body, self.unit))

    def delete_template(self, template_id) -> None:
        self._template_write("DELETE", "/api/app/customTrainingTemplate", params={"ids": int(template_id)})

    def reserve(self, date: str, code: str, status: int) -> Any:
        return self._template_write("POST", "/api/app/templateReservation", json={
            "status": int(status), "deviceType": self.device_type, "thatDay": date, "templateCode": code})

    def reserve_course(self, date: str, code: str, status: int) -> Any:
        return self.client.post("/api/app/courseReservation", {
            "status": status, "deviceType": self.device_type, "thatDay": date, "courseCode": code})

    # --- exercise library ----------------------------------------------------
    def accessories(self, *, language: str | None = None) -> list[dict]:
        language = self.client.language if language is None else resolve_language(language)
        if language not in self._accessories:
            data = self.client.get("/api/app/accessories/list", language=language)
            if data is not None and not isinstance(data, list):
                raise SpeedianceError("Speediance returned an invalid accessories catalog.")
            self._accessories[language] = [row for row in data or [] if isinstance(row, dict)]
        return self._accessories[language]

    def exercise(self, group_id) -> dict:
        return self.client.get(f"/api/app/actionLibraryGroup/{int(group_id)}", params={"isDisplay": 1}) or {}

    def exercise_batch(self, ids, *, language: str | None = None) -> list[dict]:
        rows = self.client.get("/api/app/actionLibraryGroup/list", params=[("ids", int(i)) for i in ids],
                               language=language) or []
        return [r for r in rows if isinstance(r, dict)]

    def library(self, force: bool = False, *, language: str | None = None) -> list[dict]:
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

    def _cached_library(self, path: Path) -> list[dict] | None:
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            if self._clock() - float(cached["fetched_at"]) < LIBRARY_TTL:
                return cached["items"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def _fetch_library(self, device: int, language: str) -> list[dict]:
        tabs = self.client.get("/api/app/actionLibraryTab/list", params={"deviceType": device}, language=language) or []
        order: list[int] = []
        tab_of: dict[int, str] = {}
        for tab in tabs:
            groups = self.client.get("/api/app/actionLibraryGroup/trainingPartGroup",
                                     params={"tabId": tab["id"], "deviceTypeList": device}, language=language) or []
            for group in groups:
                for action in group.get("actionLibraryGroupList") or []:
                    gid = action.get("id")
                    if gid is not None and gid not in tab_of:
                        tab_of[gid] = tab.get("name", "")
                        order.append(gid)
        items: list[dict] = []
        for start in range(0, len(order), LIBRARY_BATCH):
            for raw in self.exercise_batch(order[start:start + LIBRARY_BATCH], language=language):
                raw.setdefault("tabName", tab_of.get(raw.get("id"), ""))
                items.append(raw)
        return items

    # --- programs --------------------------------------------------------------
    def programs(self) -> list[dict]:
        return self._catalog("/api/mobile/exclusivePlan/page", PROGRAM_PAGE)

    def courses(self) -> list[dict]:
        # The course endpoint expects the plural spelling; larger page sizes can fail.
        return self._catalog("/api/app/v2/course/page", COURSE_PAGE, deviceTypes=self.device_type)

    def _catalog(self, path: str, size: int, **params: int) -> list[dict]:
        rows: list[dict] = []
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

    def program(self, program_id) -> dict:
        return self._catalog_get(f"/api/app/exclusivePlan/{int(program_id)}") or {}

    def _catalog_get(self, path: str, params=None) -> Any:
        # A read-only catalog call must not implicitly POST a password re-login.
        return self.client.request("GET", path, params=params, allow_password_relogin=False)

    def course_plan(self, course_id: int) -> dict:
        return self._get_course_plan(course_id, ai=False)

    def calendar_course_plan(self, course_id: int, calendar_type: int) -> tuple[str, dict]:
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

    def _get_course_plan(self, course_id: int, *, ai: bool, retry_missing_resource: bool = False) -> dict:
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

    def course_exercise_groups(self, ids: list[int]) -> list[dict]:
        """Read only the exercise kinds needed for one prescription, without the library cache."""
        groups = []
        for start in range(0, len(ids), LIBRARY_BATCH):
            params = [("ids", gid) for gid in ids[start:start + LIBRARY_BATCH]]
            try:
                data = self._catalog_get("/api/app/actionLibraryGroup/list", params)
            except NotFound:
                continue  # No library metadata: retain an unlabelled count.
            if isinstance(data, list):
                groups.extend(row for row in data if isinstance(row, dict))
        return groups
