"""Receive appliance alerts from the mobile app's Firebase push channel."""

import asyncio
import copy
import logging
import re
import secrets
import ssl
import time
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime

from firebase_messaging import FcmPushClient, FcmRegisterConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .alert_loc_keys import ALERT_LOCATION_KEYS, RANGE_ALERT_LOCATION_KEYS
from .api import ApiError, SubZeroClient
from .app_config import FIREBASE_CONFIG
from .const import DOMAIN
from .controls import (
    appliance_type,
    has_left_and_right_ovens,
    is_dishwasher,
    is_fridge,
    is_ice_maker,
    is_oven,
    is_wine,
)
from .coordinator import SubZeroCoordinator, firebase_alerts_issue

_LOGGER = logging.getLogger(__name__)
RETRY_INTERVAL = 300
REFRESH_INTERVAL = 3600
HEALTH_CHECK_INTERVAL = 60
# Failed attempts in a row before a repair says alerts aren't working: setup errors,
# syncs with a request Sub-Zero refused, or a listener that stopped.
FAILURES_BEFORE_REPAIR = 3


def awaiting_state(data: dict | None) -> bool:
    """Whether an appliance hasn't yet reported what kind it is, which its alerts follow."""
    if not data:
        return True
    kinds = (is_dishwasher, is_oven, is_fridge, is_wine, is_ice_maker)
    # A hood has a type but no kind with alerts.
    return not any(kind(data) for kind in kinds) and appliance_type(data) is None


def parse_alert(message: dict) -> tuple[str, datetime, int, int] | None:
    """Read only the appliance identity, code, sequence, and event time."""
    if not isinstance(message, dict) or not isinstance(data := message.get("data"), dict):
        return None
    device_id = data.get("deviceId")
    values = (data.get("value"), data.get("notifSeq"), data.get("event_time"))
    if (
        not isinstance(device_id, str)
        or not device_id
        or not all(isinstance(value, str) and value.isdecimal() for value in values)
    ):
        return None
    try:
        code, sequence, millis = map(int, values)
        timestamp = datetime.fromtimestamp(millis / 1000, UTC)
    except OverflowError, ValueError, OSError:
        return None
    return device_id, timestamp, sequence, code


def header_parameter(header: str, name: str) -> str | None:
    """Find one parameter of a Web Push header and restore its base64 padding.

    Crypto-Key and Encryption are lists of parameters in no fixed order. A sender
    that signs its messages adds p256ecdsa beside dh, and values arrive unpadded.
    """
    for part in re.split("[;,]", header):
        key, separator, value = part.partition("=")
        if separator and key.strip().lower() == name:
            value = value.strip().strip('"').rstrip("=")
            return value + "=" * (-len(value) % 4)
    return None


class PushClient(FcmPushClient):
    """firebase-messaging 0.4.5 with its unreleased fixes for encrypted messages.

    The library takes the key and salt from their headers by position and decodes
    them without restoring padding, so a header with a second parameter or an
    unpadded value raises. That stops the client before the message is
    acknowledged, and the server sends the message again on every reconnect.
    The fixes are sdb9696/firebase-messaging pull requests 37 and 43.
    """

    @staticmethod
    async def _open_connection(
        host: str, port: int, ssl_context: ssl.SSLContext
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        # Firebase leaves a TLS close unanswered, and asyncio waits 30 s for the answer
        # by default, which held up every stop and reload. As in orienw/ha-subzero 0.9.3.
        return await asyncio.open_connection(
            host=host, port=port, ssl=ssl_context, ssl_shutdown_timeout=1
        )

    def _handle_data_message(self, msg) -> None:
        try:
            try:
                super()._handle_data_message(msg)
            except Exception:
                # The library could not read the message as sent, so it reads it
                # again with the key and salt, found by name, where it expects them.
                for header in msg.app_data:
                    name = {"crypto-key": "dh", "encryption": "salt"}.get(header.key)
                    if name is not None and (value := header_parameter(header.value, name)):
                        header.value = f"{name}={value}"
                super()._handle_data_message(msg)
        except Exception as error:
            # Returning acknowledges the message, so it is not sent again.
            _LOGGER.warning(
                "Skipped a Firebase message that could not be read: %s", type(error).__name__
            )


async def async_remove_alert_subscriptions(
    client: SubZeroClient,
    psid: str,
    device_ids: Iterable[str],
    removed: Callable[[str], None] | None = None,
    failed: Callable[[str, ApiError], None] | None = None,
) -> bool:
    """Unsubscribe appliances from alerts to a phone ID; return whether all succeeded.

    `removed` and `failed` are called for each appliance as it finishes, so its
    result counts even if a later one times out.
    """
    succeeded = True
    for device_id in list(device_ids):
        try:
            await client.unsubscribe_all_alerts(psid, device_id)
        except ApiError as error:
            succeeded = False
            if failed is not None:
                failed(device_id, error)
        else:
            if removed is not None:
                removed(device_id)
    return succeeded


class FcmAlerts:
    """Keep a separate, stable Firebase client for this Home Assistant account."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: SubZeroClient,
        coordinators: dict[str, SubZeroCoordinator],
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.client = client
        self.coordinators = coordinators
        self.push: FcmPushClient | None = None
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self.received = 0
        self.last_received: str | None = None
        self.last_error: str | None = None
        self.last_sync: str | None = None
        self.subscription_healthy = False
        # Whether Sub-Zero refused a request in the last sync, as opposed to an
        # appliance that hasn't reported the state its alerts depend on.
        self._sync_refused = False
        # Appliances that hadn't reported the state their alerts depend on at the last sync.
        self._waiting: set[str] = set()
        self._failures = 0

    @callback
    def _attempt_failed(self) -> None:
        """Count a failed attempt, and raise a repair once they add up.

        Appliances keep reporting through the live connection meanwhile; only the alerts
        that Firebase would deliver sooner are missing.
        """
        self._failures += 1
        if self._failures == FAILURES_BEFORE_REPAIR:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                firebase_alerts_issue(self.entry.entry_id),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="firebase_alerts_failing",
                translation_placeholders={"name": self.entry.title},
            )

    @callback
    def _attempt_succeeded(self) -> None:
        # Whether or not this setup raised it: a reload starts counting again, and the
        # repair stays until alerts work.
        ir.async_delete_issue(self.hass, DOMAIN, firebase_alerts_issue(self.entry.entry_id))
        self._failures = 0
        self.last_error = None

    @callback
    def _save(self, **changes: object) -> None:
        # Copies, so a caller's later changes to its dict still differ from the
        # entry's data and are saved.
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, **copy.deepcopy(changes)}
        )

    @callback
    def _save_credentials(self, credentials: dict) -> None:
        self._save(fcm_credentials=credentials)

    @callback
    def _on_alert(self, message: dict, _persistent_id: str, _context: object) -> None:
        parsed = parse_alert(message)
        if parsed is None:
            return
        device_id, timestamp, sequence, code = parsed
        if coordinator := self.coordinators.get(device_id):
            self.received += 1
            self.last_received = datetime.now(UTC).isoformat()
            # An alert contains no sensor values. A new one starts a channel check,
            # which brings sensors up to date and restores push if it went silent.
            coordinator.async_receive_event(timestamp, sequence, code, source="firebase")

    @callback
    def start(self) -> None:
        self._task = self.entry.async_create_background_task(
            self.hass, self._run(), "Sub-Zero Firebase alerts"
        )

    @callback
    def start_cleanup(self) -> None:
        """Remove our alert subscriptions without connecting to Firebase."""
        self._task = self.entry.async_create_background_task(
            self.hass, self._cleanup_loop(), "Remove Sub-Zero Firebase alerts"
        )

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.wait([self._task])
        await self._close_push()

    async def _close_push(self) -> None:
        push, self.push = self.push, None
        if push is not None:
            if push.do_listen:
                await push.stop()
            await asyncio.gather(*push.tasks, return_exceptions=True)

    async def _cleanup_loop(self) -> None:
        psid = self.entry.data.get("fcm_psid")
        if not isinstance(psid, str) or not psid:
            return
        while not self._stop.is_set():
            try:
                removed = await self._remove_subscriptions(psid, set())
            except Exception as error:
                self.last_error = type(error).__name__
                _LOGGER.warning(
                    "Could not remove Firebase alert subscriptions: %s", type(error).__name__
                )
                removed = False
            if removed:
                return
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=RETRY_INTERVAL)
            except TimeoutError:
                pass

    async def _run(self) -> None:
        psid = self.entry.data.get("fcm_psid")
        if not isinstance(psid, str) or not psid:
            psid = secrets.token_hex(8)
            self._save(fcm_psid=psid)
        next_sync = 0.0
        try:
            while not self._stop.is_set():
                delay = HEALTH_CHECK_INTERVAL
                try:
                    failed = False
                    if (
                        self.push is None
                        or not self.push.do_listen
                        or (self.push.tasks and self.push.tasks[0].done())
                    ):
                        if self.push is not None and self.push.tasks:
                            # The listener stopped, as firebase-messaging's does after a
                            # few errors in a row, whether or not it ever connected. One
                            # whose setup failed never listened, and that error counted.
                            _LOGGER.debug("The Firebase alert listener stopped; restarting it")
                            failed = True
                        await self._close_push()
                        self.push = PushClient(
                            self._on_alert,
                            FcmRegisterConfig(**FIREBASE_CONFIG),
                            self.entry.data.get("fcm_credentials"),
                            self._save_credentials,
                            http_client_session=async_get_clientsession(self.hass),
                        )
                        token = await self.push.checkin_or_register()
                        await self.push.start()
                        self.last_error = None
                        next_sync = 0.0
                    else:
                        token = self.push.credentials["fcm"]["registration"]["token"]
                    if any(
                        not awaiting_state(coordinator.data)
                        for device_id in self._waiting
                        if (coordinator := self.coordinators.get(device_id)) is not None
                    ):
                        # An appliance has reported the state its alerts depend on.
                        next_sync = 0.0
                    if time.monotonic() >= next_sync:
                        self.subscription_healthy = await self._sync(psid, token)
                        if self.subscription_healthy:
                            self.last_sync = datetime.now(UTC).isoformat()
                        # An appliance without state is synced once it reports, rather than
                        # with every appliance again at the retry interval.
                        interval = RETRY_INTERVAL if self._sync_refused else REFRESH_INTERVAL
                        next_sync = time.monotonic() + interval
                        failed |= self._sync_refused
                    delay = min(delay, max(1, next_sync - time.monotonic()))
                    if failed:
                        self._attempt_failed()
                    elif self.push.is_started() and not self._sync_refused:
                        # start() returns before the listener signs in to Firebase, so
                        # only one that has signed in shows that alerts work.
                        self._attempt_succeeded()
                # Firebase and appliance requests can fail independently.
                except Exception as error:
                    self.last_error = type(error).__name__
                    self.subscription_healthy = False
                    _LOGGER.warning("Firebase alert setup failed: %s", type(error).__name__)
                    delay = RETRY_INTERVAL
                    self._attempt_failed()
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=delay)
                except TimeoutError:
                    pass
        finally:
            await self._close_push()

    async def _sync(self, psid: str, token: str) -> bool:
        """Renew our own appliance registrations and subscribe to supported codes."""
        succeeded = await self._remove_subscriptions(psid, set(self.coordinators))
        waiting: set[str] = set()
        ids = dict(self.entry.data.get("fcm_registration_ids", {}))
        for device_id, coordinator in self.coordinators.items():
            data = coordinator.data
            if awaiting_state(data):
                waiting.add(device_id)
                continue
            if is_dishwasher(data):
                family = 3
            elif is_oven(data):
                family = 2
            elif is_fridge(data) or is_wine(data) or is_ice_maker(data):
                family = 1
            else:
                # Hoods do not have an appliance alert family in the app.
                continue
            desired = {
                code: key for code, key in ALERT_LOCATION_KEYS.items() if code // 100 == family
            }
            if family == 2 and has_left_and_right_ovens(data):
                desired.update(RANGE_ALERT_LOCATION_KEYS)
            try:
                existing = await self.client.alert_registration(psid, device_id)
                registration_id = (
                    existing["id"] if existing else ids.get(device_id, str(uuid.uuid4()))
                )
                if ids.get(device_id) != registration_id:
                    ids[device_id] = registration_id
                    self._save(fcm_registration_ids=ids)
                registration = {
                    "id": registration_id,
                    "fcmToken": token,
                    "deviceId": device_id,
                    "psid": psid,
                    "mobile_name": "Home Assistant",
                }
                if existing is None or existing.get("fcmToken") != token:
                    try:
                        await self.client.register_for_alerts(
                            registration, update=existing is not None
                        )
                    except ApiError as error:
                        if error.status != 500:
                            raise
                        # The service can answer 500 even when it stored the registration.
                        _LOGGER.debug(
                            "Alert registration returned HTTP 500 for %s",
                            coordinator.device["name"],
                        )
                        try:
                            confirmed = await self.client.alert_registration(psid, device_id)
                        except ApiError:
                            confirmed = None
                        if confirmed is None or confirmed.get("fcmToken", token) != token:
                            succeeded = False
                current = await self.client.alert_types(psid, device_id)
                if obsolete := current - desired.keys():
                    await self.client.unsubscribe_alerts(psid, device_id, obsolete)
                if missing := desired.keys() - current:
                    await self.client.subscribe_alerts(
                        psid, device_id, {code: desired[code] for code in missing}
                    )
            except ApiError as error:
                _LOGGER.warning(
                    "Could not subscribe to alerts for %s: %s", coordinator.device["name"], error
                )
                succeeded = False
        self._sync_refused = not succeeded
        self._waiting = waiting
        return succeeded and not waiting

    async def _remove_subscriptions(self, psid: str, retain: set[str]) -> bool:
        """Unsubscribe appliances removed from this entry or all when turned off."""
        ids = dict(self.entry.data.get("fcm_registration_ids", {}))

        def removed(device_id: str) -> None:
            del ids[device_id]
            self._save(fcm_registration_ids=ids)

        return await async_remove_alert_subscriptions(
            self.client, psid, ids.keys() - retain, removed
        )
