#!/usr/bin/env python3
"""Read one known completion. Emit only allowlisted schema names, types and status flags."""

import datetime as dt
import json
import logging
import os
import sys
from dataclasses import replace
from pathlib import Path

from speediance_mcp.config import load_credentials
from speediance_mcp.speediance.api import SpeedianceAPI
from speediance_mcp.speediance.client import Rejected, SpeedianceClient, SpeedianceError
from speediance_mcp.speediance.course_report import COURSE_DETAIL, bind_course, checked_sets, course_day, positive_id
from speediance_mcp.speediance.parsing import parse_list_exercises
from speediance_mcp.speediance.routes import detail_path
from speediance_mcp.speediance.telemetry import rep_exercises

FIELDS = frozenset("""
trainingId courseId startTime type courseMode courseType uuid trainingPartSetsInfoList trainingPartId2 sets
actionLibraryGroupId actionLibraryName actionLibraryId finishedReps finishedCount targetCount trainingInfoDetail
actionList actionLibraryList setList rawRepList weights leftWeights rightWeights leftRopeSpeeds rightRopeSpeeds
leftWatts rightWatts leftAmplitudes rightAmplitudes forceControlScore amplitudeStableScore maxHeartRate
weight totalCapacity completionMethod dataStatType time summary speedMps trainingTime calorie trainingInfo
trainingInfoDetailList detailList exerciseList recordId reportId planId id trainingRecordId
""".split())


def shape(value, depth=0):
    # Aggregate all rows by type, never emit keys outside the fixed vocabulary.
    if depth >= 7:
        return "nested"
    if isinstance(value, dict):
        result = {k: shape(v, depth + 1) for k, v in value.items() if k in FIELDS}
        if value.keys() - FIELDS:
            result["otherTypes"] = sorted({type(v).__name__ for k, v in value.items() if k not in FIELDS})
        return result
    if isinstance(value, list):
        variants = []
        for item in value:
            item_shape = shape(item, depth + 1)
            if item_shape not in variants:
                variants.append(item_shape)
            if len(variants) == 8:
                break
        return variants
    return type(value).__name__


class ReadOnly(SpeedianceClient):
    def __init__(self, creds, go=False, **kwargs):
        super().__init__(replace(creds, password=None), **kwargs)
        self.go = go

    def request(self, method, path, **kwargs):
        if method != "GET":
            raise SpeedianceError("Read-only diagnostic.")
        return super().request(method, path, **kwargs, _retry=False, allow_password_relogin=False)

    def _headers(self, creds, login_as=None, language=None):
        headers = super()._headers(creds, login_as, language)
        if self.go:
            offset = headers["Utc_offset"]
            headers.update({"Versioncode": "40400", "Accept-Language": "en",
                            "Timezone": "GMT" + offset[:3] + ":" + offset[3:],
                            "Mobiledevices": '{"brand":"google","device":"emulator64","deviceType":"sdk_gphone64",'
                                             '"os":"","os_version":"31","manufacturer":"Google"}'})
        return headers


def diagnose(client, day, tid):
    api = SpeedianceAPI(client, Path("."))
    rows = client.request("GET", "/api/mobile/v2/report/userTrainingDataRecord",
                          params={"startDate": day.isoformat(), "endDate": (day + dt.timedelta(days=1)).isoformat()},
                          response_check="list")
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise SpeedianceError("Invalid history.")
    matches = [r for r in rows if positive_id(r.get("trainingId")) == tid]
    if len(matches) != 1 or course_day(matches[0]) != day:
        raise SpeedianceError("History mismatch.")
    record = matches[0]
    course = bind_course(record, api.calendar(day.strftime("%Y-%m"), require_list=True))
    report = {"profile": "go" if client.go else "mcp", "history": shape(record), "bound": True}
    for route in ("courseTrainingInfo", COURSE_DETAIL):
        try:
            data = client.request("GET", detail_path(route, tid), response_check="detail")
        except Rejected as exc:
            if exc.code != 20 or exc.status_code != 200:
                raise
            report[route] = {"code": 20}
            continue
        report[route] = {"shape": shape(data)}
        if route == COURSE_DETAIL:
            try:
                payload = checked_sets(data, tid, course)
            except SpeedianceError:
                report["validation"] = "unrecognized_or_conflicting"
                continue
            sets = [s for ex in parse_list_exercises(payload) for s in ex["setLog"]]
            traces = rep_exercises(payload)
            report["observed"] = {
                "completedSets": bool(sets),
                "repsAndLoad": any(s["reps"] and s["weight"] is not None for s in sets),
                "telemetry": bool(traces),
                "speeds": any(r["speedMps"] is not None for ex in traces for s in ex["sets"]
                              for side in ("left", "right") for r in s[side]),
            }
    return report


def main():
    logging.disable(logging.CRITICAL)
    try:
        if sys.argv[1:] not in ([], ["--go"]):
            raise ValueError
        home = Path(os.environ["SPEEDIANCE_MCP_HOME"])
        creds = load_credentials(home)
        day = dt.date.fromisoformat(sys.stdin.readline().strip())
        tid = positive_id(sys.stdin.readline().strip())
        if not creds or not creds.token or not tid:
            raise ValueError
        client = ReadOnly(creds, go=bool(sys.argv[1:]))
        try:
            result = diagnose(client, day, tid)
        finally:
            client.close()
        print(json.dumps(result, sort_keys=True))
        return 0 if "validation" not in result else 2
    except Exception as exc:
        # Never print server messages, URLs, credentials, dates, IDs or tracebacks.
        print(json.dumps({"stopped": type(exc).__name__}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
