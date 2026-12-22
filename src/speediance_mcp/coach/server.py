"""Single-account, direct mutual TLS transport for trusted training clients."""
from __future__ import annotations

import logging
import os
import ssl
import stat
import sys
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from .. import __version__
from ..server import bind
from ..tools.context import App
from .tools import READS, WRITES


def training_server(app: App) -> MCPServer[object]:
    if not app.coach:
        raise ValueError("Training tools require the coach request policy.")
    server: MCPServer[object] = MCPServer(name="Speediance Training", version=__version__, log_level="WARNING")
    for action in (*READS, *WRITES):
        read = action in READS
        additive = action.__name__ in {"create_workout", "schedule_workout", "log_off_machine_workout"}
        annotations = ToolAnnotations(read_only_hint=read, destructive_hint=not (read or additive), idempotent_hint=read)
        server.tool(annotations=annotations)(bind(action, app))
    return server


def endpoint(app: App, public_url: str, jobs: Path | None = None) -> ASGIApp:
    url = urlsplit(public_url)
    if (url.scheme != "https" or not url.hostname or url.username is not None or url.port == 0
            or url.path not in ("", "/") or url.query or url.fragment or not url.netloc.isascii()
            or "*" in url.netloc or any(c.isspace() for c in public_url)):
        raise ValueError("Supply the HTTPS origin used by training clients.")
    host = url.netloc.lower().removesuffix(":443")
    origin = f"https://{host}"
    http = training_server(app).streamable_http_app(
        streamable_http_path="/mcp", json_response=True, stateless_http=True, max_request_body_size=1024 * 1024,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                                     allowed_hosts=[host], allowed_origins=[origin]))
    if jobs is not None:
        if not sys.platform.startswith("linux"):
            raise ValueError("Local job sockets require Linux.")
        from .sockets import install
        app.coach_timezone = install(http, jobs.resolve(strict=True))

    async def dispatch(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            return await http(scope, receive, send)
        if scope["type"] != "http":
            return
        hosts = [v for k, v in scope["headers"] if k == b"host"]
        origins = [v for k, v in scope["headers"] if k == b"origin"]
        if scope["path"] != "/mcp" or scope.get("raw_path") != b"/mcp" or scope.get("query_string"):
            response = Response(status_code=404)
        elif scope["scheme"] != "https" or hosts != [host.encode()] or origins not in ([], [origin.encode()]):
            response = Response(status_code=403)
        else:
            return await http(scope, receive, send)
        await response(scope, receive, send)

    return dispatch


def serve(public_url: str, tls: Path, host: str, port: int, jobs: Path | None) -> int:
    previous = os.umask(0o077)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    app = App(coach=True)
    try:
        key = tls / "server.key"
        info = key.lstat()
        if not stat.S_ISREG(info.st_mode) or (os.name == "posix" and (
                info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) not in (0o400, 0o600))):
            raise PermissionError("Expected an owner-only TLS key.")
        uvicorn.run(endpoint(app, public_url, jobs), host=host, port=port, http="h11", ws="none",
                    proxy_headers=False, access_log=False, log_level="warning", lifespan="on",
                    timeout_graceful_shutdown=8, ssl_certfile=str(tls / "server.crt"),
                    ssl_keyfile=str(key), ssl_cert_reqs=ssl.CERT_REQUIRED, ssl_ca_certs=str(tls / "client-ca.crt"))
    except (OSError, ValueError):
        print("Check coach HTTPS origin, TLS files, key permissions and optional job settings.", file=sys.stderr)
        return 2
    finally:
        app.close()
        os.umask(previous)
    return 0
