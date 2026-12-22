"""Resolve custom template identities from the account's own current list."""

from __future__ import annotations

from functools import wraps
from typing import Annotated, NotRequired, Protocol, TypedDict, TypeGuard

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from ..models import JsonObject
from ..speediance.api import InvalidTemplateList
from ..speediance.client import AuthExpired, SpeedianceError
from .context import App
from .errors import translate

# Strict validation does not change the public string/integer JSON schema.
TemplateHandle = str | Annotated[int, Field(strict=True)]
REFRESH_TEMPLATES = ("Refresh with list_my_workouts and use your own unambiguous template code. "
                     "If the data still does not resolve, use the Speediance app.")
CHECK_BEFORE_RETRY = "Check the Speediance app before retrying."


class TemplateRow(TypedDict):
    id: int | str
    code: str
    name: str | None
    actionNum: object
    isDeprecated: NotRequired[object]


class TemplateOperation[**P, R](Protocol):
    def __call__(self, app: App, *args: P.args, **kwargs: P.kwargs) -> R: ...


def pin_template_scope[**P, R](fn: TemplateOperation[P, R]) -> TemplateOperation[P, R]:
    @wraps(fn)
    def scoped(app: App, *args: P.args, **kwargs: P.kwargs) -> R:
        # Renew on a harmless read before pinning. Changing account mid-write is forbidden.
        if app.coach:
            app.api.profile()
        with app.api.client.pin_template_scope():
            return fn(app, *args, **kwargs)
    return scoped


def template_write_error(app: App, exc: SpeedianceError) -> ToolError:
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


def valid_code(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())


def matching_device(row: JsonObject, device_type: int) -> bool:
    value = row.get("deviceType")
    return value is None or positive_id(value) == device_type


def template_rows(app: App, *, for_creation: bool = False) -> list[TemplateRow]:
    """A create needs all names and unique identities to distinguish new rows from edits."""
    try:
        rows = app.api.templates(require_list=True)
    except AuthExpired:
        raise
    except InvalidTemplateList as exc:
        raise ToolError(f"{exc} {REFRESH_TEMPLATES}") from exc
    except SpeedianceError as exc:
        raise ToolError(f"Could not read the workout template list. {exc} {REFRESH_TEMPLATES}") from exc
    inventory: list[TemplateRow] = []
    for row in rows:
        raw_id, code, name = row.get("id"), row.get("code"), row.get("name")
        if (not isinstance(raw_id, (int, str)) or positive_id(raw_id) is None or not valid_code(code)
                or not matching_device(row, app.api.device_type) or (for_creation and not isinstance(name, str))):
            raise ToolError(f"Speediance returned an invalid workout template list. {REFRESH_TEMPLATES}")
        record: TemplateRow = {"id": raw_id, "code": code, "name": name if isinstance(name, str) else None,
                               "actionNum": row.get("actionNum")}
        if "isDeprecated" in row:
            record["isDeprecated"] = row["isDeprecated"]
        inventory.append(record)
    if app.coach:
        owners: dict[str, int] = {}
        for record in inventory:
            ident, key = template_pair(record)
            if (ident.bit_length() > 63 or key != key.strip() or len(key) > 256 or not key.isprintable()
                    or any(owners.setdefault(alias, ident) != ident for alias in (str(ident), key))):
                raise ToolError(f"Invalid or ambiguous template identity. {REFRESH_TEMPLATES}")
    if (app.coach or for_creation) and (
            len({int(r["id"]) for r in inventory}) != len(inventory)
            or len({r["code"] for r in inventory}) != len(inventory)):
        raise ToolError(f"Speediance returned duplicate workout template identities. {REFRESH_TEMPLATES}")
    return inventory


def template_pair(row: TemplateRow) -> tuple[int, str]:
    """The normalized pair from a validated list row."""
    return int(row["id"]), row["code"]


def identity_is_unique(selected: TemplateRow, rows: list[TemplateRow]) -> bool:
    selected_id, selected_code = template_pair(selected)
    return sum(int(row["id"]) == selected_id or row["code"] == selected_code for row in rows) == 1


def select_template(app: App, handle: object, *, rows: list[TemplateRow] | None = None) -> TemplateRow:
    if app.coach and isinstance(handle, str) and handle != handle.strip():
        raise ToolError("Pass the exact template code.")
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
