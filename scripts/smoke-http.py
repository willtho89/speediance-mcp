#!/usr/bin/env python3
"""Check OAuth metadata and unauthenticated write rejection using only loopback."""

import json
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ORIGIN = "https://speediance.test"
BASE = "http://127.0.0.1:8765"
HEADERS = {"Host": "speediance.test"}


def main():
    discovery = Request(BASE + "/.well-known/oauth-protected-resource/mcp", headers=HEADERS)
    for _ in range(50):
        try:
            with urlopen(discovery, timeout=1) as response:
                doc = json.load(response)
                break
        except HTTPError:
            raise
        except URLError:
            time.sleep(0.2)
    else:
        raise RuntimeError("Private HTTP transport wasn't ready")
    if doc["resource"] != ORIGIN + "/mcp" or doc["authorization_servers"] != [ORIGIN]:
        raise RuntimeError(f"Unexpected OAuth metadata: {doc}")

    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "schedule_workout", "arguments": {"date": "2026-09-11", "course_code": "synthetic-course"}}}
    request = Request(BASE + "/mcp", json.dumps(payload).encode("utf-8"), method="POST",
                      headers={**HEADERS, "Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    try:
        with urlopen(request, timeout=2):
            raise RuntimeError("Unauthenticated MCP call unexpectedly succeeded")
    except HTTPError as exc:
        if exc.code != 401 or "resource_metadata" not in exc.headers.get("WWW-Authenticate", ""):
            raise
    print("MCP HTTP smoke passed (OAuth discovery and authenticated-write gate)")


if __name__ == "__main__":
    main()
