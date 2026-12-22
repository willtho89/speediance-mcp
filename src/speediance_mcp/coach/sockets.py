"""Linux-only interface for local schedulers. No job selection on the MCP transport."""
from __future__ import annotations

import asyncio
import fcntl
import os
import socket
import stat
import struct
import sys
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from starlette.applications import Starlette

from .settings import Jobs

DEADLINES = {"watch": 90, "followup": 145, "status": 12}


def arguments(role: str, data: bytes, today: date) -> list[str]:
    if role == "status" and len(data) == 11:
        day = date.fromisoformat(data[:-1].decode("ascii"))
        if today - timedelta(days=7) <= day <= today and data == f"{day}\n".encode():
            return [str(day)]
    if role in ("watch", "followup") and data == b"1\n":
        return []
    raise ValueError("Invalid job input.")


async def run_worker(config: Path, role: str, args: list[str]) -> bytes:
    # Each worker has a hard deadline. A killed writer leaves a journal for manual review.
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        sys.executable, "-IB", "-m", "speediance_mcp.coach.jobs", str(config), role, *args,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE))
    try:
        proc = await asyncio.shield(spawn)
        async with asyncio.timeout(DEADLINES[role]):
            output, _ = await proc.communicate()
        if proc.returncode or len(output) > 65536:
            raise ValueError("Job failed.")
        if role == "status" and output not in (b"yes\n", b"no\n", b"unknown\n"):
            raise ValueError("Invalid status.")
        output.decode("utf-8")
        return output
    finally:
        proc = await spawn
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()


@asynccontextmanager
async def listener(config: Path, role: str, settings: Jobs) -> AsyncIterator[None]:
    directory = settings.sockets / role
    path = directory / "s"
    owner = os.getuid(), os.getgid()
    zone = ZoneInfo(settings.timezone)
    active: asyncio.Task[None] | None = None

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(3):
                data = await reader.readline()
                if await reader.read(1):
                    return
            args = arguments(role, data, datetime.now(zone).date())
            result = await run_worker(config, role, args)
            writer.write(b"\0" + result)
            await asyncio.wait_for(writer.drain(), 5)
        except (OSError, ValueError, TimeoutError):
            pass
        finally:
            writer.close()

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal active
        sock = writer.get_extra_info("socket")
        try:
            _, uid, gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, getattr(socket, "SO_PEERCRED"), 12))
            if (uid, gid) == owner and (active is None or active.done()):
                active = asyncio.create_task(handle(reader, writer))
                active.add_done_callback(lambda _: writer.close())
                return
        except OSError:
            pass
        writer.close()

    async with AsyncExitStack() as stack:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if (info.st_uid, info.st_gid) != owner or stat.S_IMODE(info.st_mode) != 0o700:
            raise PermissionError("Expected owner-only job directory.")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.exists() or path.is_symlink():
            info = path.lstat()
            if (not stat.S_ISSOCK(info.st_mode) or (info.st_uid, info.st_gid) != owner
                    or stat.S_IMODE(info.st_mode) != 0o600):
                raise PermissionError("Unexpected job socket.")
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(0.1)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise OSError("Socket in use.")
        server = await asyncio.start_unix_server(accept, path=path, limit=16, start_serving=False)
        async with server:
            path.chmod(0o600)
            await server.start_serving()
            try:
                yield
            finally:
                server.close()
                if active is not None:
                    active.cancel()
                    await asyncio.gather(active, return_exceptions=True)


def install(http: Starlette, config: Path) -> str:
    settings = Jobs.model_validate_json(config.read_bytes())
    original = http.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[Mapping[str, object]]:
        async with original(app) as state, AsyncExitStack() as stack:
            for role in DEADLINES:
                await stack.enter_async_context(listener(config, role, settings))
            yield state or {}

    http.router.lifespan_context = lifespan
    return settings.timezone
