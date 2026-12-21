#!/usr/bin/env python3
"""Exercise MCP stdio without credentials or network access."""

import argparse
import json
import queue
import subprocess
import threading
from pathlib import Path


def assert_compatible(reference, candidate):
    new = {tool["name"]: tool["inputSchema"] for tool in candidate}
    for tool in reference:
        name, old = tool["name"], tool["inputSchema"]
        if name not in new:
            raise AssertionError(f"Legacy tool missing: {name}")
        now = new[name]
        if set(now.get("required", ())) - set(old.get("required", ())):
            raise AssertionError(f"{name} gained a required parameter")
        for key, schema in old.get("properties", {}).items():
            current = now.get("properties", {}).get(key)
            if current is None:
                raise AssertionError(f"Legacy parameter missing: {name}.{key}")
            ignore = {"title", "description"}
            if key in old.get("required", ()):
                ignore.add("default")  # an old mandatory selector may become optional
            old_shape = {k: v for k, v in schema.items() if k not in ignore}
            new_shape = {k: v for k, v in current.items() if k not in ignore}
            if (key in old.get("required", ()) and key not in now.get("required", ())
                    and new_shape == {"anyOf": [old_shape, {"type": "null"}]}):
                continue  # explicit optional selector, while accepting every previous value
            if old_shape != new_shape:
                raise AssertionError(f"Legacy schema changed: {name}.{key}: {old_shape!r} -> {new_shape!r}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--record-reference", type=Path, help="Record the old server's public tool schemas.")
    parser.add_argument("--compare-reference", type=Path, help="Check the candidate against recorded schemas.")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("pass the command to run after --")
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
    lines = queue.Queue()

    def read():
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    thread = threading.Thread(target=read, daemon=True)
    thread.start()

    def send(method, params=None, request_id=None):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if request_id is not None:
            message["id"] = request_id
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()
        if request_id is not None:
            line = lines.get(timeout=30)
            if line is None:
                raise RuntimeError(f"MCP server closed stdout before replying to {method} (exit {proc.poll()})")
            response = json.loads(line)
            if response.get("id") != request_id or "result" not in response:
                raise RuntimeError(f"Unexpected reply to {method}: {response}")
            return response["result"]

    try:
        init = send("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                   "clientInfo": {"name": "offline-smoke", "version": "1"}}, 1)
        if not init.get("serverInfo", {}).get("name"):
            raise RuntimeError("initialize did not identify an MCP server")
        send("notifications/initialized")
        tools = send("tools/list", request_id=2)["tools"]
        names = {tool["name"] for tool in tools}
        if args.record_reference:
            args.record_reference.write_text(json.dumps(tools, ensure_ascii=False, indent=2), encoding="utf-8")
        elif not {"check_connection", "get_calendar", "get_planned_session", "get_recovery"}.issubset(names):
            raise RuntimeError(f"Missing required tools: {sorted(names)}")
        if args.compare_reference:
            prior = json.loads(args.compare_reference.read_text(encoding="utf-8"))
            assert_compatible(prior, tools)
            print(f"Legacy schemas compatible ({len(prior)} tools)")
        connection = send("tools/call", {"name": "check_connection", "arguments": {}}, 3)
        if json.loads(connection["content"][0]["text"])["connected"] is not False:
            raise RuntimeError("The smoke must run against a fresh data directory")
        proc.stdin.close()
        if proc.wait(timeout=10):
            raise RuntimeError(f"MCP exited with status {proc.returncode}")
        print(f"MCP stdio smoke passed ({len(names)} tools, no account)")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        proc.stdin.close()
        thread.join(timeout=5)
        proc.stdout.close()


if __name__ == "__main__":
    main()
