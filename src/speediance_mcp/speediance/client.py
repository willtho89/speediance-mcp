"""HTTP client for the private Speediance mobile-app API.

Ported from hbui3/UnofficialSpeedianceWorkoutManager (MIT). Unofficial: the API can change
without notice.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, NamedTuple

import httpx2
from httpx2 import BaseTransport

from ..config import Credentials

type Query = Mapping[str, str | int] | list[tuple[str, str | int | float | bool | None]]

# The API version-gates content on the app version this client declares. 41000 = v4.10.0.
# Do NOT raise this or change it rapidly: the server answers implausibly-high or rapidly
# changing codes with an anti-abuse "Invalid nonce string" throttle.
VERSION_CODE = "41000"
HOSTS = {"Global": "api2.speediance.com", "EU": "euapi.speediance.com"}
MOBILE_DEVICES = ('{"brand":"google","device":"emulator64_x86_64_arm64","deviceType":'
                  '"sdk_gphone64_x86_64","os":"","os_version":"31","manufacturer":"Google"}')
USER_AGENT = "Dart/3.9 (dart:io)"
AUTH_CODES = {91}          # token expired
DISPLACED_CODE = 90        # "offline": another login of the same client type took this session

# Speediance keeps ONE live session per client type (the App_type header), not per account or
# device (verified live 2026-09-27). A login takes over its type's slot and signs out whoever
# held it. So logins may use a slot the user doesn't otherwise occupy; every other request is
# sent as the phone app (SOFTWARE, VERSION_CODE), which works with a token from any slot.
#   name           App_type    login Versioncode   whose slot it is
CLIENT_TYPES = {
    "phone":       ("SOFTWARE", VERSION_CODE),  # the Speediance phone app
    "gym-monster": ("HARDWARE", "1"),           # the Gym Monster itself
    "nano":        ("NANO", "1"),               # Gym Nano
    "bike":        ("BIKE", "1"),               # Speediance bike
}
DEFAULT_CLIENT_TYPE = "bike"
SUPPORTED_LANGUAGES = ("en", "de", "fr", "es", "it", "ko")
DEFAULT_LANGUAGE = "en"
# Re-logging in when displaced (code 90) is only safe on a slot no device of the user's needs;
# on the phone's or the machine's slot it would sign that device out again, back and forth.
RELOGIN_ON_DISPLACEMENT = {"nano", "bike"}


class SpeedianceError(Exception):
    """Base for Speediance failures."""


class AuthExpired(SpeedianceError):
    """Not logged in, or the token was invalidated (e.g. by a phone sign-in)."""


class LoginFailed(SpeedianceError):
    """Email/password login was refused."""


class NotSignedIn(SpeedianceError):
    """This server has no stored Speediance login (credentials.json is missing)."""


class NotFound(SpeedianceError):
    """The route does not exist (HTTP 404)."""


class WrongNamespace(SpeedianceError):
    """'Sorry. You do not have access.' — the id belongs to a different session namespace."""


class ServerError(SpeedianceError):
    """HTTP 5xx from Speediance."""


class Rejected(SpeedianceError):
    """The API answered with a non-zero body code."""

    def __init__(self, code: object, message: str, *, status_code: int | None = None) -> None:
        super().__init__(f"Speediance rejected the request (code {code}): {message}")
        self.code = code
        self.api_message = message
        self.status_code = status_code


def resolve_language(preferred: str | None = None) -> str:
    """Use a bare supported tag, never infer it from the host's locale."""
    raw = preferred or os.environ.get("SPEEDIANCE_LANGUAGE") or DEFAULT_LANGUAGE
    bare = re.split(r"[-_.@]", raw.strip(), maxsplit=1)[0].lower() if isinstance(raw, str) else ""
    return bare if bare in SUPPORTED_LANGUAGES else DEFAULT_LANGUAGE


def _tz_headers() -> dict[str, str]:
    now = datetime.now().astimezone()
    offset = now.utcoffset() or timedelta(0)
    minutes = int(offset.total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    minutes = abs(minutes)
    tz_name = os.environ.get("TZ") or (time.tzname[0] if time.tzname else "GMT")
    # HTTP headers must be ASCII; localized Windows zone names ("Mitteleuropäische Zeit") aren't.
    # Utc_offset still carries the real offset.
    if not tz_name.isascii():
        tz_name = "GMT"
    return {"Timezone": tz_name, "Utc_offset": f"{sign}{minutes // 60:02d}{minutes % 60:02d}"}


class SnapshotTooLarge(SpeedianceError):
    """The first page is full and the service reports more rows."""

    def __init__(self, total: int) -> None:
        super().__init__("The requested page did not contain the whole list.")
        self.total = total


class TemplateScope(NamedTuple):
    user_id: str
    region: str
    device_type: int
    unit: str


def _account_scope(creds: Credentials | None) -> TemplateScope | None:
    return TemplateScope(creds.user_id, creds.region, creds.device_type, creds.unit) if creds else None


def _is_partial_response(resp: httpx2.Response) -> bool:
    return resp.status_code == 206 or "Content-Range" in resp.headers or any(
        {"next", "prev", "previous"}.intersection(link.get("rel", "").lower().split())
        for link in resp.links.values()
    )


def _has_partial_marker(metadata: Mapping[str, object]) -> bool:
    return any(
        metadata.get(key) for key in ("partial", "isPartial", "hasMore", "hasNext", "nextPage", "nextCursor")
    )


def _check_complete_snapshot(
    resp: httpx2.Response, *objects: object, label: str, list_count: int | None = None,
) -> None:
    partial = f"Speediance returned a partial {label}."
    wrong_length = "Speediance list length disagrees with the reported total."
    if _is_partial_response(resp):
        raise SpeedianceError(partial)
    size = resp.request.url.params.get("pageSize")
    full_page = list_count is not None and size is not None and size.isdecimal() and list_count >= int(size)
    counted = "X-Total-Count" in resp.headers
    if counted and list_count is not None and resp.headers["X-Total-Count"] != str(list_count):
        raise SpeedianceError(wrong_length)

    # Only an empty list may explicitly report zero pages. A later page is
    # incomplete even if it's the last one; no metadata source can override another.
    allowed_pages = ("0", "1") if list_count == 0 else ("1",)
    total_pages = None
    for obj in objects:
        if not isinstance(obj, dict):
            continue
        for metadata in (obj, obj.get("pagination")):
            if not isinstance(metadata, dict):
                continue
            if (_has_partial_marker(metadata) or metadata.get("complete", True) is not True
                    or metadata.get("isComplete", True) is not True or str(metadata.get("pageNo", 1)) != "1"):
                raise SpeedianceError(partial)
            if "totalPages" in metadata:
                pages = str(metadata["totalPages"])
                if pages not in allowed_pages:
                    raise SpeedianceError(partial)
                if total_pages is not None and pages != total_pages:
                    raise SpeedianceError(f"Speediance returned conflicting {label} page counts.")
                total_pages = pages
            if list_count is not None:
                for key in ("total", "totalCount"):
                    if key in metadata:
                        counted = True
                        total = metadata[key]
                        if full_page and type(total) is int and total > list_count:
                            raise SnapshotTooLarge(total)
                        if not ((type(total) is int and total == list_count) or total == str(list_count)):
                            raise SpeedianceError(wrong_length)
    if full_page and not counted and total_pages is None:
        raise SpeedianceError(f"Speediance returned a full {label} page without a total.")


class SpeedianceClient:
    def __init__(
        self,
        creds: Credentials | None,
        *,
        region: str | None = None,
        transport: BaseTransport | None = None,
        min_interval: float = 1.0,
        on_credentials: Callable[[Credentials], object] | None = None,
        reload_credentials: Callable[[], Credentials | None] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        timeout: float = 30.0,
        coach_home: Path | None = None,
    ) -> None:
        self.creds = creds
        self.region = region or (creds.region if creds else "Global")
        if self.region not in HOSTS:
            raise ValueError(f"region must be one of {sorted(HOSTS)}")
        self._http = httpx2.Client(base_url=f"https://{HOSTS[self.region]}", transport=transport,
                                   timeout=timeout)
        self._min_interval = min_interval
        self._sleep = sleep
        self._clock = clock
        self._last: float | None = None
        self._throttle_lock = threading.Lock()
        self._auth_lock = threading.Lock()
        self._coach_home = coach_home
        self._on_credentials = on_credentials
        self._reload_credentials = reload_credentials
        self._pinned_scope: ContextVar[TemplateScope | None] = ContextVar("template_account_scope", default=None)

    @contextmanager
    def pin_template_scope(self) -> Iterator[None]:
        """Keep all requests in an operation on the same account, device and unit, even on token refresh."""
        scope = self._pinned_scope.get() or _account_scope(self.creds)
        if scope is None:
            raise AuthExpired("Not logged in to Speediance.")
        token = self._pinned_scope.set(scope)
        try:
            self._check_scope(self.creds)
            yield
        finally:
            self._pinned_scope.reset(token)

    def _check_scope(self, creds: Credentials | None) -> None:
        scope = self._pinned_scope.get()
        if scope is None:
            return
        disk = self._reload_credentials() if self._reload_credentials else creds
        if self.region != scope.region or _account_scope(creds) != scope or _account_scope(disk) != scope:
            raise SpeedianceError("Speediance account, region, device or unit changed during the template operation.")

    @property
    def template_settings(self) -> tuple[int, str]:
        scope = self._pinned_scope.get() or _account_scope(self.creds)
        return (scope.device_type, scope.unit) if scope else (1, "kg")

    @property
    def language(self) -> str:
        return resolve_language(self.creds.language if self.creds else None)

    def _throttle(self) -> None:
        with self._throttle_lock:
            now = self._clock()
            if self._last is not None:
                wait = self._min_interval - (now - self._last)
                if wait > 0:
                    self._sleep(wait)
                    now = self._clock()
            self._last = now

    def _headers(self, creds: Credentials | None, login_as: str | None = None,
                 language: str | None = None) -> dict[str, str]:
        app_type, version_code = CLIENT_TYPES[login_as] if login_as else ("SOFTWARE", VERSION_CODE)
        headers = {
            "Timestamp": str(int(time.time() * 1000)),
            "Versioncode": version_code,
            "Mobiledevices": MOBILE_DEVICES,
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "App_type": app_type,
            "Accept-Language": resolve_language(language) if language is not None else resolve_language(
                creds.language if creds else self.language),
            **_tz_headers(),
        }
        if creds:
            headers["App_user_id"] = creds.user_id
            headers["Token"] = creds.token
        return headers

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Query | None = None,
        json: object = None,
        auth: bool = True,
        _retry: bool = True,
        _login_as: str | None = None,
        language: str | None = None,
        allow_password_relogin: bool = True,
        response_check: Literal["list", "detail", "write"] | None = None,
    ) -> object:
        if auth and not self.creds:
            raise AuthExpired("Not logged in to Speediance.")
        self._throttle()
        creds = self.creds if auth else None
        if auth:
            self._check_scope(creds)
        if auth and not creds:
            raise AuthExpired("Not logged in to Speediance.")
        sent_token = creds.token if creds else None
        try:
            resp = self._http.request(method, path, params=params, json=json,
                                      headers=self._headers(creds, _login_as, language))
        except httpx2.TransportError as exc:
            raise SpeedianceError(f"Could not reach Speediance: {exc}") from exc
        if auth:
            self._check_scope(self.creds)
        if resp.status_code == 404:
            raise NotFound(f"Speediance has no route {method} {path}")
        if resp.status_code >= 500:
            raise ServerError(f"Speediance server error (HTTP {resp.status_code})")
        try:
            body = resp.json()
        except ValueError as exc:
            raise SpeedianceError(f"Unexpected non-JSON response (HTTP {resp.status_code})") from exc
        is_dict = isinstance(body, dict)
        code = body.get("code") if is_dict else None
        message = (body.get("message") or body.get("msg") or "") if is_dict else ""
        if response_check and is_dict and "code" in body and type(code) is not int:
            raise SpeedianceError("Speediance returned an invalid response code.")
        expired = resp.status_code == 401 or code in AUTH_CODES
        displaced = code == DISPLACED_CODE and auth and not expired
        if expired or displaced:
            client_type = creds.client_type if creds else DEFAULT_CLIENT_TYPE
            allow_password = allow_password_relogin and (not displaced or client_type in RELOGIN_ON_DISPLACEMENT)
            if self._coach_home is not None:
                _retry = _retry and method == "GET"
                allow_password = allow_password and client_type == "bike"
            # A new token cannot tell us whether the server already applied the write.
            if (auth and _retry and response_check != "write"
                    and self._relogin(sent_token, allow_password=allow_password)):
                return self.request(method, path, params=params, json=json, auth=auth, _retry=False,
                                    allow_password_relogin=allow_password_relogin, language=language,
                                    response_check=response_check)
            if displaced:
                raise AuthExpired(f"Speediance was signed in elsewhere with the same client type ({client_type}), "
                                  "which ended this session.")
            raise AuthExpired(message or "Speediance login expired.")
        if code not in (None, 0):
            if "do not have access" in message.lower():
                raise WrongNamespace(message)
            raise Rejected(code, message, status_code=resp.status_code)
        if response_check:
            if not resp.is_success:
                raise SpeedianceError(f"Speediance returned HTTP {resp.status_code}.")
            if is_dict and body.get("success", True) is not True:
                raise SpeedianceError("Speediance did not report success.")
        if response_check == "write" and not (body is True or (is_dict and type(code) is int and code == 0)):
            raise SpeedianceError("Speediance returned no valid acknowledgement for the template change.")
        data = body.get("data") if is_dict else body
        if response_check == "list":
            _check_complete_snapshot(resp, body, label="list", list_count=len(data) if isinstance(data, list) else None)
        if response_check == "detail":
            _check_complete_snapshot(resp, body, data, label="template detail")
        return data

    def get(self, path: str, params: Query | None = None, *, language: str | None = None) -> object:
        return self.request("GET", path, params=params, language=language)

    def post(self, path: str, json: object) -> object:
        return self.request("POST", path, json=json)

    def delete(self, path: str, params: Query | None = None) -> object:
        return self.request("DELETE", path, params=params)

    @contextmanager
    def _renewal_lock(self) -> Iterator[None]:
        # A local job and the HTTP process may both see the same expired token.
        with self._auth_lock:
            if self._coach_home is None or os.name != "posix":
                yield
            else:
                import fcntl
                with (self._coach_home / ".renew.lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    yield

    def _relogin(self, stale_token: str | None, allow_password: bool = True) -> bool:
        """Recover from an auth failure of a request sent with `stale_token`. True means retry.

        The disk reload never touches a device (it only reads a token some other process, such as
        a remote sign-in, already wrote), so it always runs. Only the password re-login can steal a
        device's slot (code 90 on the phone's or the machine's client type) — `allow_password=False`
        skips it there."""
        with self._renewal_lock():
            self._check_scope(self.creds)
            if self.creds and self.creds.token != stale_token:
                return True  # another thread already refreshed the token
            if self._reload_credentials:
                # The user may have re-run `speediance-mcp login` while this process was running.
                disk = self._reload_credentials()
                if disk is None:
                    # credentials.json is gone: the user ran `speediance-mcp logout`. Never undo
                    # that with the password this process still holds in memory.
                    return False
                if disk.token and disk.token != stale_token:
                    self._check_scope(disk)
                    self.creds = disk
                    return True
            if not allow_password or self._pinned_scope.get() is not None:
                return False
            if not (self.creds and self.creds.password):
                return False
            try:
                self.login(self.creds.email, self.creds.password, remember=True,
                           device_type=self.creds.device_type, client_type=self.creds.client_type)
            except SpeedianceError:
                return False
            return True

    def login(self, email: str, password: str, *, remember: bool = False, device_type: int = 1,
              client_type: str | None = None, unit: str | None = None,
              language: str | None = None) -> Credentials:
        client_type = client_type or DEFAULT_CLIENT_TYPE
        if client_type not in CLIENT_TYPES:
            raise ValueError(f"client_type must be one of {', '.join(CLIENT_TYPES)}")
        if language is None and self.creds and email.lower() == self.creds.email.lower():
            language = self.creds.language
        saved_language = resolve_language(language) if language else None
        header_language = resolve_language(saved_language)
        try:
            verify = self.request("POST", "/api/app/v2/login/verifyIdentity",
                                  json={"type": 2, "userIdentity": email}, auth=False, _login_as=client_type,
                                  language=header_language)
            if isinstance(verify, dict):
                if verify.get("isExist") is False:
                    raise LoginFailed("No Speediance account uses that email. Register in the Speediance app first.")
                if verify.get("hasPwd") is False:
                    raise LoginFailed("That account has no password yet. Set one in the Speediance app first.")
            data = self.request("POST", "/api/app/v2/login/byPass",
                                json={"userIdentity": email, "password": password, "type": 2}, auth=False,
                                _login_as=client_type, language=header_language)
        except Rejected as exc:
            raise LoginFailed(exc.api_message or "Login was rejected.") from exc
        except AuthExpired as exc:
            raise LoginFailed(str(exc)) from exc
        if not isinstance(data, dict) or not data.get("token") or not data.get("appUserId"):
            raise LoginFailed("Speediance's login response had no token.")
        # Only the phone-type login reports the account's display unit (`unit`: 1 = lb). NANO/BIKE
        # responses carry `weightUnit` instead, which is 0 even on lb accounts (verified live
        # 2026-09-28) -- so never infer kg from a missing field: keep what we know.
        unit_value: str | None
        if data.get("unit") is not None:
            unit_value = "lb" if data.get("unit") == 1 else "kg"
        else:
            unit_value = unit or (self.creds.unit if self.creds else None)
        if unit_value not in ("lb", "kg"):
            raise LoginFailed("Speediance doesn't report whether this account uses lb or kg for this client type. "
                              "Sign in again with --unit lb or --unit kg (whatever the Speediance app shows).")
        self.creds = Credentials(
            email=email, token=data["token"], user_id=str(data["appUserId"]),
            unit=unit_value, region=self.region,
            device_type=device_type, password=password if remember else None, client_type=client_type,
            language=saved_language,
        )
        if self._on_credentials:
            self._on_credentials(self.creds)
        return self.creds

    def logout(self) -> None:
        try:
            self.request("POST", "/api/app/login/logout", json={}, _retry=False)
        except SpeedianceError:
            pass

    def close(self) -> None:
        self._http.close()
