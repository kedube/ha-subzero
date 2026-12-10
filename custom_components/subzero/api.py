"""Authenticated appliance commands and SignalR notifications."""

import asyncio
import base64
import json
import logging
import math
import random
import time
import uuid
from collections import Counter, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import AsyncExitStack, aclosing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import aiohttp
from yarl import URL

from .app_config import APP_HEADERS, AUTH_HEADERS
from .auth import CLIENT_ID, SCOPES, TOKEN_URL, InvalidAuth
from .const import (
    FAULT_SEVERITIES,
    MAX_RECONNECT_DELAY,
    RECONNECT_DELAY,
    STATE_KEYS,
    WRITABLE_BOOLEAN_KEYS,
    WRITABLE_INTEGER_KEYS,
)

API_BASE = "https://prod.iot.subzero.com"
# The API that appliance commands, opening update channels among them, go to.
APPLIANCE_API = "consumerapp"
# Sub-Zero's live-update service runs on Azure SignalR Service, whose hosts are
# `<name>.service.signalr.net`. negotiateUser names the one to use.
SIGNALR_DOMAIN = "service.signalr.net"
SEPARATOR = "\x1e"
PING_INTERVAL = 15
# Seconds a new notification connection has to open and answer the handshake.
CONNECT_TIMEOUT = 30
# How many recent notification connections, and failed attempts to open one,
# diagnostics list, newest last.
RECENT_CONNECTIONS = 10
# Longest close reason or SignalR error text diagnostics keep.
MAX_CLOSE_TEXT = 200
# How many recent rate limits diagnostics list, newest last.
RECENT_RATE_LIMITS = 10
# Diagnostics count requests over the last hour, by name.
REQUEST_WINDOW = 3600
# Requests remembered for the count: far more than an hour's.
MAX_LOGGED_REQUESTS = 5000
# Seconds to wait when the SignalR service refuses a connection without saying how
# long: the first wait, which doubles with each refusal in a row, up to the longest.
SIGNALR_RETRY_FIRST = 60
SIGNALR_RETRY_MAX = 600
# What the SignalR service's 429 says when it holds as many connections as Sub-Zero's
# capacity allows, as orienw/ha-subzero 0.7.5 found. One frees up only when another
# client disconnects, so the wait doesn't grow: from this many seconds up to double.
CONNECTION_LIMIT_TEXT = "Connection count reaches limit"
CONNECTION_LIMIT_RETRY = 120
# Seconds after renewing the token during which a refused request doesn't renew it
# again, as orienw/ha-subzero 0.9.2 does. Each refused request renewed it before.
REFUSED_RENEWAL_INTERVAL = 60
# The most JSON string layers a value may be wrapped in. Sub-Zero's notifications wrap
# each value in one, so this leaves room for more without decoding a string endlessly.
MAX_STRING_LAYERS = 8

_LOGGER = logging.getLogger(__name__)


def notification_lifetime(token: str) -> float:
    """Renew independently of the account token, even while pings keep arriving."""
    try:
        claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))
        expiry = float(claims["exp"])
        issued = claims.get("iat")
        start = float(issued) if type(issued) in (int, float) else time.time()
        if math.isfinite(expiry - start):
            # The socket outlasts its token, so renewing late is harmless; too often is not.
            return max(300, min(3000, expiry - start - 60))
    except ValueError, TypeError, KeyError, IndexError, OverflowError:
        pass
    return 3000


class ApiError(Exception):
    """The cloud service or appliance could not complete a request."""

    def __init__(self, message, status: int | None = None):
        super().__init__(message)
        self.status = status


class Refused(ApiError):
    """HTTP 401 or 403 to a request made with the account's token.

    A renewed token may fix it. If one doesn't, signing in again couldn't either, since
    that gives the same kind of token, so it is only this request's error.
    """


class RateLimited(ApiError):
    """Wait before making another request to the same API.

    `request` names the request Sub-Zero refused, which may be an earlier one than the
    request that raised this, since a refusal holds back the rest of its API.
    """

    def __init__(self, retry_after: float, request: str | None = None):
        self.retry_after = max(1, retry_after)
        self.request = request
        super().__init__(self._message())

    def _message(self) -> str:
        if self.request is None:
            return "Sub-Zero temporarily limited requests."
        return (
            f"Sub-Zero temporarily limited requests ({self.request}, "
            f"retrying in {round(self.retry_after)} s)."
        )


class ConnectionLimitReached(RateLimited):
    """Sub-Zero's live-update service has no free connections.

    One frees up only when another client disconnects, so waiting longer doesn't help.
    """

    def _message(self) -> str:
        return (
            "Sub-Zero's live-update service has no free connections "
            f"(retrying in {round(self.retry_after)} s)."
        )


def rate_limit_scope(url: URL) -> str:
    """The API a 429 holds back: the one that sent it.

    Sub-Zero's APIs share a host behind Azure API Management, which limits each API on
    its own, and differ in their first path segment (`consumerapp`, `signal-r`,
    `fault-notifications`). On 2026-11-14 fault reads went through between refused
    attempts to connect. The SignalR service and sign-in are hosts of their own.
    """
    if url.origin() == URL(API_BASE):
        return next((part for part in url.path.split("/") if part), "")
    if is_signalr_endpoint(url):
        return "signalr"
    return "sign-in"


def is_signalr_endpoint(url: str | URL) -> bool:
    """Whether `url` is on one of Azure SignalR Service's hosts, over HTTPS.

    As orienw/ha-subzero 0.9.4 does, any `<name>.service.signalr.net` is accepted, so a
    move to another instance of the service doesn't stop live updates.
    """
    url = URL(url)
    name, _, domain = (url.raw_host or "").partition(".")
    return (
        url.scheme == "https"
        and url.port == 443
        and url.user is None
        and url.password is None
        and bool(name)
        and domain == SIGNALR_DOMAIN
    )


def request_counts(log: Iterable[tuple[float, str, bool]], now: float) -> dict:
    """How many of each request were sent, and held back by a rate limit, lately."""
    sent: Counter[str] = Counter()
    held: Counter[str] = Counter()
    for at, name, was_held in log:
        if now - at <= REQUEST_WINDOW:
            (held if was_held else sent)[name] += 1
    return {"sent": dict(sorted(sent.items())), "held": dict(sorted(held.items()))}


def error_summary(error: BaseException) -> str:
    """Describe an error for diagnostics and logs.

    The integration's own messages are fixed text. Other errors, including the
    network error behind one of ours, show only their type, because their text can
    hold URLs with connection IDs.
    """
    if not isinstance(error, ApiError | InvalidAuth):
        return type(error).__name__
    cause = error.__cause__ or error.__context__
    if cause is None or isinstance(cause, ApiError | InvalidAuth):
        return str(error)
    return f"{error} ({type(cause).__name__})"


def socket_end(message: aiohttp.WSMessage, close_code: int | None) -> dict:
    """Record how the notification socket ended, for diagnostics.

    A `close` message means the server sent a close frame. `closed` with code 1000
    means the connection ended without one, and with 1006 that it was lost.
    """
    end: dict = {"message": message.type.name.lower(), "close_code": close_code}
    if message.type is aiohttp.WSMsgType.CLOSE and isinstance(message.extra, str):
        end["reason"] = message.extra[:MAX_CLOSE_TEXT]
    elif message.type is aiohttp.WSMsgType.ERROR and isinstance(message.data, BaseException):
        end["error"] = type(message.data).__name__
    return end


@dataclass(frozen=True)
class Appliance:
    id: str
    name: str
    temperature_unit: str | None


@dataclass(frozen=True)
class StateUpdate:
    properties: dict
    full: bool


@dataclass(frozen=True)
class ApplianceFault:
    code: str | None
    severity: int
    active: bool
    created: str
    description: str | None


def fault_record(fault: ApplianceFault) -> dict:
    record = {}
    if fault.code is not None:
        record["code"] = fault.code
    record["severity"] = FAULT_SEVERITIES.get(fault.severity, "unknown")
    if fault.description is not None:
        record["description"] = fault.description
    record["created"] = fault.created
    return record


@dataclass(frozen=True)
class ChannelOpened:
    """The appliance accepted its update channel."""


@dataclass(eq=False)
class _Connection:
    """A notification connection that is open and ready to listen to."""

    websocket: aiohttp.ClientWebSocketResponse
    # Closes the socket.
    closer: AsyncExitStack
    # Messages that arrived with the handshake.
    pending: str
    # When it is due to be replaced, in monotonic time.
    renew_at: float
    # The connection that replaced it, once one opens.
    replacement: _Connection | None = None


def token_state(tokens: dict, previous: dict | None = None) -> dict:
    previous = previous or {}
    try:
        access = tokens["access_token"]
        if not isinstance(access, str) or not access:
            raise ValueError
        identity = tokens.get("id_token")
        if identity is not None and (not isinstance(identity, str) or not identity):
            raise ValueError
        bearer = identity or access
        claims = json.loads(base64.urlsafe_b64decode(bearer.split(".")[1] + "=="))
        if not isinstance(claims, dict):
            raise ValueError
        user_id = claims.get("mergedId") or claims["sub"]
        refresh = tokens.get("refresh_token") or previous["refresh_token"]
        lifetime = tokens.get("id_token_expires_in" if identity else "expires_in")
        if tokens.get("expires_at"):
            expires_at = float(tokens["expires_at"])
        elif lifetime is not None:
            expires_at = time.time() + float(lifetime)
        else:
            expires_at = float(claims["exp"])
        if (
            not isinstance(user_id, str)
            or not user_id
            or not isinstance(refresh, str)
            or not refresh
            or not math.isfinite(expires_at)
        ):
            raise ValueError
    except KeyError, ValueError, IndexError, TypeError, OverflowError:
        raise InvalidAuth("Sub-Zero returned incomplete login tokens.") from None
    if user_id != user_id.lower():
        _LOGGER.debug("Normalizing account ID casing for cloud notifications")
    state = {
        "access_token": access,
        "refresh_token": refresh,
        "expires_at": expires_at,
        "user_id": user_id.lower(),
        "api_user_id": user_id,
    }
    if identity is not None:
        state["id_token"] = identity
    return state


def retry_delay(value: str | None) -> float:
    if value:
        try:
            delay = float(value)
            return max(1, delay) if math.isfinite(delay) else 600
        except ValueError:
            try:
                return max(1, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
            except TypeError, ValueError, OverflowError:
                pass
    return 600


def signalr_retry_delay(refusals: int) -> float:
    """How long to wait after the SignalR service refuses a connection with a 429.

    It sends no Retry-After. Azure's SignalR service refuses when it holds as many
    connections as Sub-Zero's capacity allows, or when too many clients negotiate at
    once, and Microsoft suggests a random delay before reconnecting. `refusals` counts
    the refusals in a row before this one; each doubles the wait.
    """
    wait = SIGNALR_RETRY_FIRST * 2 ** min(refusals, 10) * random.uniform(1, 1.25)
    return min(SIGNALR_RETRY_MAX, wait)


async def _connection_limit(response: aiohttp.ClientResponse) -> bool:
    """Whether a 429 from the SignalR service says it has no free connections."""
    try:
        return CONNECTION_LIMIT_TEXT in await response.text(errors="replace")
    except aiohttp.ClientError, TimeoutError:
        return False


def _object(value, expected=dict) -> dict | list:
    layers = 0
    while isinstance(value, str):
        if layers == MAX_STRING_LAYERS:
            # Each layer reads the whole string again.
            raise ApiError("Sub-Zero sent an invalid notification.")
        try:
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                decoded = json.loads(f'"{value}"')
                if decoded == value:
                    raise ValueError
                value = decoded
        except ValueError, RecursionError:
            raise ApiError("Sub-Zero sent an invalid notification.") from None
        layers += 1
    if not isinstance(value, expected):
        raise ApiError("Sub-Zero sent an invalid notification.")
    if layers > 1:
        _LOGGER.debug("Decoded %d JSON string layers", layers)
    return value


def _parse_fault(item) -> ApplianceFault | None:
    if not isinstance(item, dict):
        return None
    created = item.get("createdTime")
    if not isinstance(created, str):
        return None
    try:
        datetime.fromisoformat(created)
    except ValueError:
        return None
    severity = item.get("corporateSeverity", 1)
    if type(severity) is not int:
        severity = 1
    active = item.get("active")
    if isinstance(active, str):
        active = active == "true"
    else:
        active = active is True
    code = item.get("fault")
    description = item.get("description")
    return ApplianceFault(
        code if isinstance(code, str) else None,
        severity,
        active,
        created,
        description if isinstance(description, str) else None,
    )


def _rejected(response: dict) -> bool:
    """Whether an appliance command result carries a non-zero status."""
    for depth in range(3):
        status = response.get("status")
        if status is not None and (type(status) is not int or status != 0):
            return True
        if depth == 2 or response.get("pload") is None:
            break
        response = _object(response["pload"])
    return False


def _check_control_response(response: dict, message: str) -> None:
    if _rejected(response):
        raise ApiError(message)
    response = _object(response.get("resp", response))
    if _rejected(response):
        raise ApiError(message)
    for _ in range(2):
        if "status" in response or response.get("pload") is None:
            break
        response = _object(response["pload"])
    if response and "status" not in response:
        raise ApiError(message)


def validate_ice_delay(duration: int, start_offset: int, recurring: bool) -> None:
    if (
        type(duration) is not int
        or duration not in range(0, 43201, 3600)
        or type(start_offset) is not int
        or not 0 <= start_offset < 86400
        or type(recurring) is not bool
    ):
        raise ValueError("Enter a delay of 1 to 12 hours within the next day.")


def notification_records(properties: dict) -> list[dict]:
    records = [properties] if "notif_seq" in properties else properties.get("notifs")
    if not isinstance(records, list):
        return []
    return [
        {key: record[key] for key in ("notif_seq", "notif_type", "timestamp")}
        for record in records
        if isinstance(record, dict)
        and type(record.get("notif_seq")) is int
        and type(record.get("notif_type")) is int
        and isinstance(record.get("timestamp"), str)
    ]


def parse_notification(
    event: dict, user_id: str, device_ids: list[str]
) -> tuple[str, StateUpdate | None] | None:
    """Read state from response, property-change, or root payloads."""
    if event.get("type") != 1 or event.get("target") != "ConnectedApplianceMessage":
        return None
    arguments = event.get("arguments", [])
    if not isinstance(arguments, list):
        raise ApiError("Sub-Zero sent invalid notification arguments.")
    if len(arguments) == 2:
        if not isinstance(arguments[0], str) or arguments[0].lower() != user_id.lower():
            _LOGGER.debug("Ignoring a notification addressed to another account")
            return None
        envelope = _object(arguments[1])
    elif len(arguments) == 1:
        envelope = _object(arguments[0])
    else:
        return None
    device_id = envelope.get("DeviceId")
    if not isinstance(device_id, str) or not device_id:
        raise ApiError("Sub-Zero sent a notification without an appliance.")
    if device_id not in device_ids:
        _LOGGER.debug("Ignoring a notification for an unselected appliance")
        return None
    payload = _object(envelope.get("Payload"))
    if "api.async_channel" not in payload:
        return None
    message = _object(payload["api.async_channel"])
    if message.get("device_id", device_id) != device_id:
        _LOGGER.debug("Ignoring a notification with conflicting appliance IDs")
        return None
    properties = _object(message.get("pload"))
    message_type = message.get("type")
    _LOGGER.debug(
        "Appliance %d notification: type=%s, payload keys=%s",
        device_ids.index(device_id) + 1,
        message_type if isinstance(message_type, int) else "unknown",
        sorted(properties),
    )
    wrapper = "root"
    for key in ("resp", "props"):
        if properties.get(key) is not None:
            properties = _object(properties[key])
            wrapper = key
            break
    _LOGGER.debug(
        "Appliance %d notification: wrapper=%s, state keys=%s",
        device_ids.index(device_id) + 1,
        wrapper,
        sorted(properties),
    )
    if "notif_seq" in properties:
        records = notification_records(properties)
        properties = {
            key: value
            for key, value in properties.items()
            if key not in {"notif_seq", "notif_type", "timestamp"}
        }
        properties["notifs"] = records
    if not properties or (wrapper == "root" and properties.keys().isdisjoint(STATE_KEYS)):
        return device_id, None
    model = properties.get("appliance_model")
    full = wrapper != "props" and isinstance(model, str) and bool(model)
    return device_id, StateUpdate(properties, full=full)


class SubZeroClient:
    """One account's API token and connection; passwords are not needed."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        subscription_key: str,
        tokens: dict,
        on_tokens: Callable[[dict], Awaitable[None]] | None = None,
    ):
        self.session = session
        self.subscription_key = subscription_key
        self.tokens = token_state(tokens)
        if "id_token" not in self.tokens:
            # Refresh existing logins once to obtain an ID token.
            self.tokens["expires_at"] = 0
        self.on_tokens = on_tokens
        self._refresh_lock = asyncio.Lock()
        # When the token was last renewed, by time.monotonic().
        self._renewed_at = -math.inf
        # Until when each API (rate_limit_scope) is held back by a 429, which request
        # it refused, and whether the SignalR service had no free connections.
        self._holds: dict[str, tuple[float, str, bool]] = {}
        # 429s in a row from the SignalR service, for signalr_retry_delay.
        self._signalr_refusals = 0
        # Recent 429s: when, which request, and the wait Sub-Zero asked for.
        self.rate_limits: deque[dict] = deque(maxlen=RECENT_RATE_LIMITS)
        # (monotonic time, request name, held back) for each request, for request_counts.
        self.request_log: deque[tuple[float, str, bool]] = deque(maxlen=MAX_LOGGED_REQUESTS)
        self.push_connected = False
        self._renewal_requested = False
        # Counts notification connections, so a message can be matched to the one
        # it arrived on.
        self.connections = 0
        # When recent connections started and ended, and why they ended.
        self.connection_history: deque[dict] = deque(maxlen=RECENT_CONNECTIONS)
        # Attempts to open a connection that failed, with when and why. `renewal` marks
        # attempts to replace a connection, which kept delivering meanwhile.
        self.failed_connections: deque[dict] = deque(maxlen=RECENT_CONNECTIONS)
        self.notification_stats: dict[str, int | str | None] = {
            "received": 0,
            "ignored": 0,
            "invalid": 0,
            "last_received": None,
        }
        # Any message from a selected appliance, including ones without state, shows
        # that its update channel is still delivering.
        self.last_messages: dict[str, str] = {}
        # When the latest appliance message arrived, in monotonic seconds.
        self.last_message_at: float | None = None

    @property
    def _api_token(self) -> str:
        return self.tokens.get("id_token", self.tokens["access_token"])

    def request_counts(self) -> dict:
        """Requests in the last hour by name, sent and held back by a rate limit."""
        return request_counts(self.request_log, time.monotonic())

    async def _json(
        self,
        method: str,
        url: str | URL,
        *,
        name: str,
        token_request=False,
        appliance_command=False,
        list_response=False,
        any_response=False,
        headers: dict[str, str] | None = None,
        **kwargs,
    ) -> dict | list:
        """Send a request named `name` for diagnostics, a name without IDs in it."""
        scope = rate_limit_scope(URL(url))
        now = time.monotonic()
        held_until, refused, full = self._holds.get(scope, (0.0, "", False))
        if held_until > now:
            self.request_log.append((now, name, True))
            raise (ConnectionLimitReached if full else RateLimited)(held_until - now, refused)
        self.request_log.append((now, name, False))
        try:
            async with self.session.request(
                method,
                url,
                headers={**(AUTH_HEADERS if token_request else APP_HEADERS), **(headers or {})},
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=40),
                **kwargs,
            ) as response:
                if response.status == 429:
                    header = response.headers.get("Retry-After")
                    full = (
                        header is None and scope == "signalr" and await _connection_limit(response)
                    )
                    if full:
                        delay = random.uniform(CONNECTION_LIMIT_RETRY, 2 * CONNECTION_LIMIT_RETRY)
                    elif header is None and scope == "signalr":
                        delay = signalr_retry_delay(self._signalr_refusals)
                        self._signalr_refusals += 1
                    else:
                        delay = retry_delay(header)
                    self._holds[scope] = (time.monotonic() + delay, name, full)
                    # Once per refusal: requests held back meanwhile aren't sent or logged.
                    _LOGGER.warning(
                        "Sub-Zero refused a %s request (HTTP 429)%s; requests to its %s API "
                        "wait %d s%s",
                        name,
                        ", as its live-update service has no free connections" if full else "",
                        scope,
                        round(delay),
                        "" if header is not None else ", as it gave no Retry-After",
                    )
                    self.rate_limits.append(
                        {
                            "time": datetime.now(UTC).isoformat(),
                            "request": name,
                            "api": scope,
                            "retry_after": round(delay),
                            # Whether Sub-Zero said how long to wait, or the default applies.
                            "retry_after_sent": header is not None,
                            # Whether the SignalR service had no free connections.
                            "connection_limit": full,
                        }
                    )
                    raise (ConnectionLimitReached if full else RateLimited)(delay, name)
                if scope == "signalr":
                    self._signalr_refusals = 0
                if token_request and response.status in (400, 401, 403):
                    raise InvalidAuth("Sub-Zero requires a new sign-in.")
                # The SignalR service's token comes from negotiateUser, which the next
                # connection asks for again, so its refusal is an ordinary error.
                if response.status in (401, 403) and scope != "signalr":
                    raise Refused(
                        f"Sub-Zero refused the request (HTTP {response.status}).",
                        status=response.status,
                    )
                if appliance_command and (200 <= response.status < 300 or response.status == 500):
                    body = (await response.text(errors="replace")).strip()
                    if response.status < 300 and body in ("", "OK", '"OK"'):
                        return {}
                    try:
                        result = _object(body)
                    except ApiError:
                        result = None
                    if (
                        response.status == 500
                        and isinstance(result, dict)
                        and result.get("Message", result.get("message")) == "OK"
                    ):
                        return {}
                    if response.status < 300:
                        if isinstance(result, dict):
                            return result
                        raise ApiError("Sub-Zero returned an invalid API response.")
                if response.status != 200:
                    raise ApiError(
                        f"Sub-Zero returned HTTP {response.status}.", status=response.status
                    )
                if any_response:
                    # Alert requests answer with an ID string, true, a list, or nothing.
                    body = (await response.text(errors="replace")).strip()
                    try:
                        return json.loads(body) if body else None
                    except ValueError:
                        raise ApiError("Sub-Zero returned an invalid API response.") from None
                try:
                    payload = await response.json(content_type=None)
                    if list_response:
                        return _object(payload, expected=(dict, list))
                    if isinstance(payload, list):
                        raise ApiError("Sub-Zero returned an invalid API response.")
                    return _object(payload)
                # _object's own error is about notifications: an empty body, say, isn't one.
                except ValueError, ApiError:
                    raise ApiError("Sub-Zero returned an invalid API response.") from None
        except aiohttp.ClientError, TimeoutError:
            raise ApiError("Could not connect to Sub-Zero.") from None

    async def refresh(self, *, rejected_token: str | None = None) -> None:
        async with self._refresh_lock:
            if self.tokens["expires_at"] > time.time() + 300 and (
                self._api_token != rejected_token
                # A token renewed this recently that's refused won't do better renewed again.
                or time.monotonic() - self._renewed_at < REFUSED_RENEWAL_INTERVAL
            ):
                return
            data = await self._json(
                "POST",
                TOKEN_URL,
                name="token refresh",
                token_request=True,
                data={
                    "grant_type": "refresh_token",
                    "client_id": CLIENT_ID,
                    "refresh_token": self.tokens["refresh_token"],
                    "scope": SCOPES,
                },
            )
            updated = token_state(data, self.tokens)
            if updated["user_id"].lower() != self.tokens["user_id"].lower():
                raise InvalidAuth("Sub-Zero refreshed a different account.")
            self.tokens = updated
            self._renewed_at = time.monotonic()
            if self.on_tokens:
                await self.on_tokens(dict(updated))

    async def _request(
        self,
        method: str,
        path: str,
        *,
        name: str,
        user_id: str | None = None,
        list_response=False,
        extra_headers: dict[str, str] | None = None,
        **kwargs,
    ) -> dict | list:
        await self.refresh()
        token = self._api_token
        headers = {
            "Authorization": "Bearer " + token,
            "Ocp-Apim-Subscription-Key": self.subscription_key,
            "Userid": user_id or self.tokens["api_user_id"],
            "Accept": "application/json",
            **(extra_headers or {}),
        }
        url = API_BASE + path
        try:
            return await self._json(
                method, url, name=name, headers=headers, list_response=list_response, **kwargs
            )
        except Refused:
            # Retried once with a renewed token. Only a refused renewal needs a new
            # sign-in; a refusal of a fresh token is this request's own error.
            await self.refresh(rejected_token=token)
            if self._api_token == token:
                raise
        headers["Authorization"] = "Bearer " + self._api_token
        headers["Userid"] = user_id or self.tokens["api_user_id"]
        return await self._json(
            method, url, name=name, headers=headers, list_response=list_response, **kwargs
        )

    async def appliances(self) -> list[Appliance]:
        data = await self._request("GET", "/consumerapp/user/devices", name="appliance list")
        if not isinstance(data.get("devices"), list):
            raise ApiError("Sub-Zero did not return the appliance list.")
        account_id = data.get("mySubZeroUniqueUserId")
        if isinstance(account_id, str) and account_id.lower() != self.tokens["user_id"].lower():
            _LOGGER.debug("The appliance list names a different account id than the sign-in")
        appliances = []
        for device in data["devices"]:
            if (
                not isinstance(device, dict)
                or not isinstance(device.get("id"), str)
                or not device["id"]
                or not isinstance(device.get("name") or "Sub-Zero", str)
            ):
                raise ApiError("Sub-Zero returned an invalid appliance list.")
            appliances.append(
                Appliance(
                    device["id"],
                    device.get("name") or "Sub-Zero",
                    device.get("temperatureUnitForAppliance"),
                )
            )
        return appliances

    async def _command(self, device_id: str, command: str, params: dict | None = None) -> dict:
        if command not in {"get", "open_cloud_async", "set", "reset_air_filter", "exit_delay"}:
            raise ValueError("Unsupported appliance command")
        payload = {"cmd": command}
        if params is not None:
            payload["params"] = params
        path = "/consumerapp/device/" + quote(device_id, safe="") + "/directmethod/executeAPICmd"
        return await self._request(
            "POST",
            path,
            name=command,
            json={"req_id": str(uuid.uuid4()), "pload": payload},
            appliance_command=True,
        )

    async def state(self, device_id: str) -> dict:
        data = await self._command(device_id, "get")
        if _rejected(data):
            raise ApiError("The appliance rejected the status request.")
        data = _object(data.get("resp", data))
        if _rejected(data):
            raise ApiError("The appliance rejected the status request.")
        if not isinstance(data.get("appliance_model"), str):
            raise ApiError("The appliance did not return a status snapshot.")
        return data

    async def open_channel(self, device_id: str) -> None:
        response = await self._command(device_id, "open_cloud_async")
        if _rejected(response) or _rejected(_object(response.get("resp", {}))):
            raise ApiError("The appliance rejected opening its update channel.")

    async def set_property(self, device_id: str, key: str, value: bool | int) -> None:
        if not (
            key in WRITABLE_BOOLEAN_KEYS
            and type(value) is bool
            or key in WRITABLE_INTEGER_KEYS
            and type(value) is int
        ):
            raise ValueError("Unsupported setting or value type")
        response = await self._command(device_id, "set", {key: value})
        _check_control_response(response, "Sub-Zero rejected the setting.")

    async def reset_air_filter(self, device_id: str) -> None:
        response = await self._command(device_id, "reset_air_filter")
        _check_control_response(response, "Sub-Zero rejected the air filter reset.")

    async def set_ice_delay(
        self, device_id: str, duration: int, start_offset: int = 0, recurring: bool = False
    ) -> None:
        validate_ice_delay(duration, start_offset, recurring)
        properties = {"delay_duration": duration}
        if duration:
            properties = {
                **({"delay_start_offset": start_offset} if start_offset else {}),
                **properties,
                "delay_recurring": recurring,
            }
        response = await self._command(device_id, "set", properties)
        _check_control_response(response, "Sub-Zero rejected the ice delay.")

    async def exit_ice_delay(self, device_id: str) -> dict:
        response = await self._command(device_id, "exit_delay")
        if _rejected(response):
            raise ApiError("Sub-Zero rejected ending the ice delay.")
        properties = _object(response.get("resp", response))
        if _rejected(properties):
            raise ApiError("Sub-Zero rejected ending the ice delay.")
        return properties

    async def appliance_faults(self, device_id: str) -> list[ApplianceFault]:
        path = "/fault-notifications/v1/notifications/device/" + quote(device_id, safe="")
        try:
            data = await self._request("GET", path, name="faults", list_response=True)
        except ApiError as error:
            if error.status == 404:
                return []
            raise
        if not isinstance(data, list):
            raise ApiError("Sub-Zero returned an invalid API response.")
        faults = []
        for item in data:
            if fault := _parse_fault(item):
                faults.append(fault)
        return faults

    async def fault_metadata(self, code: str, applies_to: str) -> dict | None:
        path = (
            "/faults-meta-data/v1/Search?code="
            + quote(code, safe="")
            + "&appliesTo="
            + quote(applies_to, safe="")
        )
        try:
            data = await self._request("GET", path, name="fault details", list_response=True)
        except ApiError, InvalidAuth:
            return None
        if not isinstance(data, list) or not data:
            return None
        item = data[-1]
        if not isinstance(item, dict):
            return None
        metadata = {}
        if isinstance(item.get("title"), str):
            metadata["title"] = item["title"]
        steps = item.get("resolutionSteps")
        if isinstance(steps, str):
            metadata["resolution_steps"] = steps
        elif isinstance(steps, list) and steps and all(isinstance(step, str) for step in steps):
            metadata["resolution_steps"] = "\n".join(steps)
        return metadata or None

    async def _alerts_request(
        self, method: str, path: str, psid: str | None = None, *, name: str, **kwargs
    ):
        """Send a phone alert request the way the app does, with its device ID as `uuid`."""
        return await self._request(
            method,
            "/consumerapp/api/notification" + path,
            name=name,
            extra_headers={"uuid": psid} if psid else None,
            any_response=True,
            **kwargs,
        )

    async def alert_registration(self, psid: str, device_id: str) -> dict | None:
        """Return the alert registration of a phone ID for an appliance, if there is one.

        Like the app, read the response as a list and take the appliance's record.
        """
        try:
            data = await self._alerts_request(
                "GET",
                f"/registrations/devices/{quote(psid, safe='')}/appliances/"
                + quote(device_id, safe=""),
                psid,
                name="alert registration",
            )
        except ApiError as error:
            if error.status == 404:
                return None
            raise
        return next(
            (
                record
                for record in (data if isinstance(data, list) else [data])
                if isinstance(record, dict)
                and isinstance(record.get("id"), str)
                and record.get("deviceId", device_id) == device_id
            ),
            None,
        )

    async def register_for_alerts(self, registration: dict, *, update: bool) -> None:
        """Create or update an appliance's alert registration, as the app does."""
        await self._alerts_request(
            "PUT" if update else "POST",
            "/registrations",
            name="alert registration update" if update else "alert registration create",
            json=registration,
        )

    async def alert_types(self, psid: str, device_id: str) -> set[int]:
        """Return the alert codes a phone ID receives for an appliance."""
        data = await self._alerts_request(
            "GET",
            f"/devices/{quote(psid, safe='')}/appliances/{quote(device_id, safe='')}/events",
            psid,
            name="alert types",
        )
        codes = set()
        for item in data if isinstance(data, list) else ():
            value = item.get("valueType") if isinstance(item, dict) else None
            if isinstance(value, int | str) and str(value).isdecimal():
                codes.add(int(value))
        return codes

    async def subscribe_alerts(self, psid: str, device_id: str, keys: dict[int, str]) -> None:
        """Receive the given alert codes, each with the app's localization key."""
        await self._alerts_request(
            "POST",
            f"/devices/{quote(psid, safe='')}/events",
            psid,
            name="alert subscribe",
            json=[
                {
                    "deviceId": device_id,
                    "mutable_content": False,
                    "valueType": code,
                    "body_loc_key": key,
                    "sound": None,
                    "clickAction": None,
                }
                for code, key in sorted(keys.items())
            ],
        )

    async def unsubscribe_alerts(self, psid: str, device_id: str, codes: set[int]) -> None:
        await self._alerts_request(
            "DELETE",
            f"/devices/{quote(psid, safe='')}/events/type",
            psid,
            name="alert unsubscribe",
            json={"valueTypes": [str(code) for code in sorted(codes)], "deviceId": device_id},
        )

    async def unsubscribe_all_alerts(self, psid: str, device_id: str) -> None:
        """Stop every alert to a phone ID for an appliance.

        No request removes the registration itself, so this is all the cleanup there is.
        """
        if codes := await self.alert_types(psid, device_id):
            await self.unsubscribe_alerts(psid, device_id, codes)

    def renew_connection(self) -> None:
        """Replace the notification connection, which reopens every appliance channel.

        The replacement opens within one ping interval, while the current connection
        keeps delivering.
        """
        self._renewal_requested = True

    async def watch(
        self, device_ids: list[str]
    ) -> AsyncIterator[tuple[str, StateUpdate | ApiError | ChannelOpened]]:
        """Deliver channel events and pushed updates until the connection fails.

        Each connection is replaced before it closes, so a renewal that fails, such as
        one the SignalR service refuses, leaves the current connection delivering.
        """
        try:
            try:
                connection: _Connection | None = await self._connect()
            except Exception as error:
                # _listen records failed renewals, and each connection how it ended.
                self.failed_connections.append(
                    {
                        "time": datetime.now(UTC).isoformat(),
                        "error": error_summary(error),
                        "renewal": False,
                    }
                )
                raise
            while connection is not None:
                try:
                    async with aclosing(self._listen(connection, device_ids)) as updates:
                        async for event in updates:
                            yield event
                finally:
                    with suppress(aiohttp.ClientError, TimeoutError):
                        await connection.closer.aclose()
                connection = connection.replacement
        finally:
            self.push_connected = False

    async def _connect(self) -> _Connection:
        """Open a notification connection, ready to listen to."""
        info = await self._request(
            "POST", "/signal-r/negotiateUser", name="negotiateUser", user_id=self.tokens["user_id"]
        )
        try:
            endpoint = URL(info["url"])
            access_token = info["accessToken"]
            if not is_signalr_endpoint(endpoint) or not isinstance(access_token, str):
                raise ValueError
        except KeyError, TypeError, ValueError:
            raise ApiError("Sub-Zero returned an unexpected notification endpoint.") from None
        headers = {"Authorization": "Bearer " + access_token}
        renew_at = time.monotonic() + notification_lifetime(access_token)
        negotiate = endpoint.with_path(
            endpoint.path.rstrip("/") + "/negotiate", keep_query=True
        ).update_query(negotiateVersion=1)
        transport = await self._json(
            "POST",
            negotiate,
            name="SignalR negotiate",
            headers={
                **headers,
                "X-Requested-With": "FlutterHttpClient",
                "Content-Type": "text/plain;charset=UTF-8",
            },
        )
        connection = transport.get("connectionToken") or transport.get("connectionId")
        if not connection:
            raise ApiError("Sub-Zero did not open a notification connection.")
        ws_url = endpoint.with_scheme("wss" if endpoint.scheme == "https" else "ws").update_query(
            id=connection
        )
        try:
            async with AsyncExitStack() as stack:
                # A server that accepts the connection and then says nothing would
                # otherwise hold push down for as long as the session's own timeout.
                async with asyncio.timeout(CONNECT_TIMEOUT):
                    websocket = await stack.enter_async_context(
                        self.session.ws_connect(
                            ws_url, headers={**APP_HEADERS, **headers}, max_msg_size=262144
                        )
                    )
                    await websocket.send_str('{"protocol":"json","version":1}' + SEPARATOR)
                    first = await websocket.receive(timeout=20)
                if first.type != aiohttp.WSMsgType.TEXT or SEPARATOR not in first.data:
                    raise ApiError("Sub-Zero did not complete the notification handshake.")
                handshake, pending = first.data.split(SEPARATOR, 1)
                if _object(handshake) != {}:
                    raise ApiError("Sub-Zero rejected the notification handshake.")
                # Whoever watches the connection closes the socket.
                closer = stack.pop_all()
        except aiohttp.ClientError, TimeoutError:
            raise ApiError("Could not maintain Sub-Zero's notification connection.") from None
        return _Connection(websocket, closer, pending, renew_at)

    async def _listen(
        self, current: _Connection, device_ids: list[str]
    ) -> AsyncIterator[tuple[str, StateUpdate | ApiError | ChannelOpened]]:
        """Deliver one connection's messages until it fails or its replacement opens.

        From its renewal time, or on request, the replacement opens alongside it. When
        that fails, this connection keeps delivering and the replacement is tried again
        later; Microsoft documents that a WebSocket connection outlasts its SignalR
        token. Once the replacement opens, it is left in `current.replacement` and the
        stream ends. Messages are read on this connection until then, so a message
        that arrived on both may come twice, but none that arrived only here is lost.
        """
        websocket, pending, renew_at = current.websocket, current.pending, current.renew_at
        # This connection opens every channel, so it settles any renewal requested so far.
        self._renewal_requested = False
        self.push_connected = True
        self.connections += 1
        connection = {
            "started": datetime.now(UTC).isoformat(),
            # When it is due to be replaced, from the SignalR token's lifetime.
            "renews_after_seconds": round(renew_at - time.monotonic()),
            "ended": None,
            "end": None,
        }
        self.connection_history.append(connection)
        end = "closed"
        channel_events: deque[tuple[str, ApiError | ChannelOpened]] = deque()
        # Set with each channel event, so one is delivered as it happens rather than
        # with the next message or ping.
        channel_event = asyncio.Event()
        pending_channels = set(device_ids)

        def report(device_id: str, event: ApiError | ChannelOpened) -> None:
            channel_events.append((device_id, event))
            channel_event.set()

        async def open_channels() -> None:
            backoff = RECONNECT_DELAY
            retrying = False
            while pending_channels:
                limited = 0.0
                for index, device_id in enumerate(device_ids, 1):
                    if device_id not in pending_channels:
                        continue
                    _LOGGER.debug("Opening update channel for appliance %d", index)
                    try:
                        await self.open_channel(device_id)
                    except RateLimited as error:
                        if not retrying:
                            raise
                        # Only appliances whose channel already failed are left. The
                        # channels that opened keep delivering, so the limit postpones
                        # the retry instead of ending the connection.
                        limited = error.retry_after
                        break
                    except ApiError as error:
                        if device_id in pending_channels:
                            report(device_id, error)
                    else:
                        _LOGGER.debug("Update channel accepted for appliance %d", index)
                        if device_id in pending_channels:
                            # Unless pushed state already showed it open.
                            report(device_id, ChannelOpened())
                            pending_channels.discard(device_id)
                if pending_channels:
                    await asyncio.sleep(max(backoff, limited) + random.uniform(0, 5))
                    backoff = min(backoff * 2, MAX_RECONNECT_DELAY)
                    retrying = True

        opening = asyncio.create_task(open_channels())
        receiving = asyncio.create_task(websocket.receive())
        reported = asyncio.create_task(channel_event.wait())
        tasks: set[asyncio.Task] = {opening, receiving, reported}
        # The replacement being opened, and why: "lifetime" or "renewal" (on request).
        replacing: asyncio.Task[_Connection] | None = None
        renewal = "lifetime"
        # When a replacement that failed may be tried again.
        retry_at = 0.0
        backoff = RECONNECT_DELAY
        try:
            try:
                next_ping = time.monotonic() + PING_INTERVAL
                last_received = time.monotonic()
                while True:
                    while channel_events:
                        yield channel_events.popleft()
                    while SEPARATOR in pending:
                        frame, pending = pending.split(SEPARATOR, 1)
                        if not frame:
                            continue
                        try:
                            event = _object(frame)
                        except ApiError as error:
                            self.notification_stats["invalid"] += 1
                            _LOGGER.debug("Skipping invalid notification frame: %s", error)
                            continue
                        if event.get("type") == 7:
                            error = event.get("error")
                            connection["socket"] = {
                                "message": "signalr_close",
                                "error": error[:MAX_CLOSE_TEXT] if isinstance(error, str) else None,
                                "allow_reconnect": event.get("allowReconnect"),
                            }
                            raise ApiError("Sub-Zero closed the notification connection.")
                        if (
                            event.get("type") != 1
                            or event.get("target") != "ConnectedApplianceMessage"
                        ):
                            continue
                        self.notification_stats["received"] += 1
                        self.notification_stats["last_received"] = datetime.now(UTC).isoformat()
                        self.last_message_at = time.monotonic()
                        try:
                            parsed = parse_notification(event, self.tokens["user_id"], device_ids)
                        except ApiError as error:
                            self.notification_stats["invalid"] += 1
                            _LOGGER.debug("Skipping invalid appliance notification: %s", error)
                            continue
                        if parsed is not None:
                            self.last_messages[parsed[0]] = datetime.now(UTC).isoformat()
                        if parsed is None or parsed[1] is None:
                            self.notification_stats["ignored"] += 1
                            continue
                        device_id, update = parsed
                        if (
                            device_id in pending_channels
                            and not update.properties.keys().isdisjoint(STATE_KEYS)
                        ):
                            # State pushed before the channel opened shows that it delivers,
                            # so it isn't opened, and an error from opening it doesn't count.
                            pending_channels.discard(device_id)
                            yield device_id, ChannelOpened()
                        yield device_id, update
                    now = time.monotonic()
                    if replacing is not None and replacing.done():
                        tasks.discard(replacing)
                        attempt, replacing = replacing, None
                        try:
                            current.replacement = attempt.result()
                        except ApiError as error:
                            limit = error.retry_after if isinstance(error, RateLimited) else 0
                            delay = max(backoff, limit) + random.uniform(0, 5)
                            retry_at = now + delay
                            backoff = min(backoff * 2, MAX_RECONNECT_DELAY)
                            self.failed_connections.append(
                                {
                                    "time": datetime.now(UTC).isoformat(),
                                    "error": error_summary(error),
                                    # The current connection kept delivering.
                                    "renewal": True,
                                }
                            )
                            _LOGGER.info(
                                "Could not renew Sub-Zero's notification connection, so the "
                                "current one stays open and renewal is retried in %d s: %s",
                                delay,
                                error_summary(error),
                            )
                        else:
                            end = renewal
                            return
                    if replacing is None:
                        # A replacement opens every channel, so while a 429 holds the
                        # appliance API back, it would only end the connection that works.
                        retry_at = max(retry_at, self._holds.get(APPLIANCE_API, (0.0,))[0])
                    if (
                        replacing is None
                        and now >= retry_at
                        and (now >= renew_at or self._renewal_requested)
                    ):
                        renewal = "lifetime" if now >= renew_at else "renewal"
                        _LOGGER.debug("Renewing the notification connection (%s)", renewal)
                        replacing = asyncio.create_task(self._connect())
                        tasks.add(replacing)
                    if now - last_received > 60:
                        raise ApiError("Sub-Zero's notification connection stopped responding.")
                    if now >= next_ping:
                        await websocket.send_str('{"type":6}' + SEPARATOR)
                        next_ping = now + PING_INTERVAL
                    wake = next_ping
                    if replacing is None:
                        # A renewal requested while waiting is noticed by the next ping.
                        due = now if self._renewal_requested else renew_at
                        wake = min(wake, max(retry_at, due))
                    await asyncio.wait(
                        tasks,
                        timeout=max(0.1, wake - time.monotonic()),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if reported.done():
                        # The events are yielded at the top of the loop.
                        channel_event.clear()
                        tasks.discard(reported)
                        reported = asyncio.create_task(channel_event.wait())
                        tasks.add(reported)
                    if opening.done():
                        opening.result()
                        tasks.discard(opening)
                    if not receiving.done():
                        continue
                    message = receiving.result()
                    if message.type != aiohttp.WSMsgType.TEXT:
                        connection["socket"] = socket_end(message, websocket.close_code)
                        raise ApiError("Sub-Zero's notification connection disconnected.")
                    tasks.remove(receiving)
                    receiving = asyncio.create_task(websocket.receive())
                    tasks.add(receiving)
                    last_received = time.monotonic()
                    pending += message.data
                    if len(pending) > 262144:
                        raise ApiError("Sub-Zero sent an oversized notification.")
            except Exception as error:
                end = error_summary(error)
                raise
            finally:
                connection.update(ended=datetime.now(UTC).isoformat(), end=end)
                unfinished = [opening, receiving, reported]
                if replacing is not None:
                    unfinished.append(replacing)
                for task in unfinished:
                    task.cancel()
                await asyncio.gather(*unfinished, return_exceptions=True)
                if (
                    replacing is not None
                    and not replacing.cancelled()
                    and replacing.exception() is None
                ):
                    # It opened as this connection ended, so nothing will listen to it.
                    with suppress(aiohttp.ClientError, TimeoutError):
                        await replacing.result().closer.aclose()
        except aiohttp.ClientError, TimeoutError:
            raise ApiError("Could not maintain Sub-Zero's notification connection.") from None
