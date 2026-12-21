#!/usr/bin/env python3
"""Exercise MCP stdio without credentials or network access."""

import argparse
import json
import queue
import subprocess
import threading


def main():
    parser = argparse.ArgumentParser(description=__doc__)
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
        if not {"check_connection", "get_calendar", "get_planned_session", "get_recovery"}.issubset(names):
            raise RuntimeError(f"Missing required tools: {sorted(names)}")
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
