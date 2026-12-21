"""Resolve custom template identities from the account's own current list."""

from __future__ import annotations

from functools import wraps
from typing import Annotated

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from ..speediance.client import AuthExpired, SpeedianceError
from .errors import translate

# Strict validation does not change the public string/integer JSON schema.
TemplateHandle = str | Annotated[int, Field(strict=True)]
REFRESH_TEMPLATES = ("Refresh with list_my_workouts and use your own unambiguous template code. "
                     "If the data still does not resolve, use the Speediance app.")
CHECK_BEFORE_RETRY = "Check the Speediance app before retrying."


def pin_template_scope(fn):
    @wraps(fn)
    def scoped(app, *args, **kwargs):
        with app.api.client.pin_template_scope():
            return fn(app, *args, **kwargs)
    return scoped


def template_write_error(app, exc: SpeedianceError) -> ToolError:
    return ToolError(f"The template change could not be confirmed. {CHECK_BEFORE_RETRY} {translate(exc, app)}")


def positive_id(value: object) -> int | None:
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and value and value[0] != "0" and value.isascii() and value.isdecimal():
        try:
            return int(value)
        except ValueError:  # Too many digits to send as an integer.
            pass
    return None


def valid_code(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def matching_device(row: dict, device_type: int) -> bool:
    value = row.get("deviceType")
    return value is None or positive_id(value) == device_type


def template_rows(app, *, require_unique: bool = False) -> list[dict]:
    try:
        rows = app.api.templates(require_list=True)
    except AuthExpired:
        raise
    except SpeedianceError as exc:
        raise ToolError(f"Could not read the workout template list. {REFRESH_TEMPLATES}") from exc
    if any(not isinstance(row, dict) or positive_id(row.get("id")) is None or not valid_code(row.get("code"))
           or not matching_device(row, app.api.device_type)
           for row in rows):
        raise ToolError(f"Speediance returned a malformed workout template identity. {REFRESH_TEMPLATES}")
    if require_unique and (len({int(row["id"]) for row in rows}) != len(rows)
                           or len({row["code"] for row in rows}) != len(rows)):
        raise ToolError(f"Speediance returned duplicate workout template identities. {REFRESH_TEMPLATES}")
    return rows


def template_pair(row: dict) -> tuple[int, str]:
    """The normalized pair from a validated list row."""
    return int(row["id"]), row["code"]


def identity_is_unique(selected: dict, rows: list[dict]) -> bool:
    selected_id, selected_code = template_pair(selected)
    return sum(int(row["id"]) == selected_id or row["code"] == selected_code for row in rows) == 1


def select_template(app, handle: object, *, rows: list[dict] | None = None) -> dict:
    if valid_code(handle) or (type(handle) is int and handle > 0):
        exact = str(handle)
        key = exact.strip()
    else:
        raise ToolError("Pass a nonblank template code or a positive integer ID from list_my_workouts.")
    if rows is None:
        rows = template_rows(app)
    matches = [row for row in rows if row["code"] in (exact, key) or str(row["id"]) == key]
    if not matches:
        raise ToolError(f"No workout template {key!r}. {REFRESH_TEMPLATES}")
    if len(matches) == 1 and identity_is_unique(matches[0], rows):
        return matches[0]
    raise ToolError(f"Workout template {key!r} is ambiguous. {REFRESH_TEMPLATES}")
