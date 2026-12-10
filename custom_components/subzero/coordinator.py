"""Push updates with bounded reconnect attempts."""

import asyncio
import logging
import random
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Collection
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, tzinfo
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    ApiError,
    ApplianceFault,
    ChannelOpened,
    ConnectionLimitReached,
    RateLimited,
    StateUpdate,
    SubZeroClient,
    error_summary,
    notification_records,
    validate_ice_delay,
)
from .auth import InvalidAuth
from .const import (
    CONF_FIREBASE_ALERTS,
    CONF_FOLLOW_UP_CHECKS,
    CONF_SHARED_CONNECTION_CHECK,
    CONF_SHOW_SIDEBAR_PANEL,
    CONTROL_CONFIRM_TIMEOUT,
    CONTROL_PUSH_TIMEOUT,
    DEFAULT_SHOW_SIDEBAR_PANEL,
    DOMAIN,
    DOOR_KEYS,
    FAULT_EVENT_CODES,
    FAULT_METADATA_APPLIES_TO_BY_SERIES,
    FAULT_REFRESH_DELAY,
    ICE_DELAY_KEYS,
    KITCHEN_TIMERS,
    MAX_EVENT_HISTORY,
    MAX_RECONNECT_DELAY,
    PRIVATE_KEYS,
    PUSH_LOSS_GRACE,
    RECONNECT_DELAY,
    STABLE_CONNECTION,
    STATE_KEYS,
    UNCOMPARED_READ_KEYS,
)
from .controls import (
    SABBATH_LOCKED,
    appliance_brand,
    appliance_datetime,
    appliance_type,
    clock_zone,
    control_matches,
    excluded_properties,
    held_for_start,
    ice_mode,
    ice_mode_properties,
    is_ice_maker,
    sabbath_allows,
    sabbath_enabled,
    start_properties,
    start_temperature,
    supports_air_filter_reset,
    validate_control_properties,
    wash_cancel_enabled,
)

_LOGGER = logging.getLogger(__name__)
INITIAL_STATE_TIMEOUT = 16
# The app sends a fallback get when no properties arrive this many seconds
# after it opens a channel.
SNAPSHOT_TIMEOUT = 16
# A new alert starts a check this many seconds later. Alerts come in bursts, so they
# start at most one check per appliance per interval.
ALERT_CHECK_DELAY = 2
ALERT_CHECK_INTERVAL = timedelta(minutes=1)
# Push alone keeps state otherwise. After an alert, and while a door reports open,
# a follow-up check also runs this long after the last pushed update, for the
# watch below after an alert and for a door that stays open.
FOLLOW_UP_CHECK_INTERVAL = timedelta(minutes=3)
ALERT_WATCH = timedelta(minutes=10)
DOOR_WATCH = timedelta(minutes=15)
# With the shared connection check on, one appliance's channel is checked whenever
# the connection goes this long without a message.
CONNECTION_CHECK_INTERVAL = timedelta(minutes=3)
# While push can't confirm an appliance's state, its status is read this often. Each
# read that works keeps it available for another PUSH_LOSS_GRACE.
OUTAGE_READ_INTERVAL = timedelta(minutes=1)
# Sequence 0 does not tell events apart, so a live event with it copies an earlier
# Firebase alert only within this many seconds of it.
SEQUENCE_ZERO_COPY_WINDOW = timedelta(seconds=5)
# How many silent reopens and connection renewals diagnostics list, newest last.
RECENT_PUSH_EVENTS = 10
# How many recent channel checks diagnostics list, newest last.
RECENT_CHECKS = 20
# How many unrecognized property keys diagnostics list, and the longest kept, so a
# cloud that invents keys can't grow them without end.
MAX_UNRECOGNIZED_KEYS = 100
MAX_UNRECOGNIZED_KEY_LENGTH = 100
# Set to "check" while a channel check that got no snapshot reads status. That read
# compares state with what push reported, and is skipped on a rate limit while state
# is healthy.
_read_reason: ContextVar[str | None] = ContextVar("subzero_read_reason", default=None)


async def _await_unless_unloaded(task: asyncio.Task) -> None:
    """Wait for a background task, which unloading the entry cancels, even if the
    caller is cancelled; a cancellation the caller didn't get becomes an error."""
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        if (current := asyncio.current_task()) is not None and current.cancelling():
            raise
        raise HomeAssistantError("The Sub-Zero integration unloaded first.") from None


def selected_devices(entry: ConfigEntry) -> dict[str, dict]:
    """Return the appliance selection, including entries awaiting migration."""
    if "device_id" in entry.data:
        return {
            entry.data["device_id"]: {
                "name": entry.title,
                "temperature_unit": entry.data.get("temperature_unit"),
            }
        }
    return entry.options.get("devices", entry.data["devices"])


def follow_up_checks_enabled(entry: ConfigEntry) -> bool:
    """Follow-up checks run unless the owner turns them off."""
    return entry.options.get(CONF_FOLLOW_UP_CHECKS) is not False


def sidebar_panel_enabled(entry: ConfigEntry) -> bool:
    """The sidebar panel shows the entry's appliances unless the owner turns it off."""
    return entry.options.get(CONF_SHOW_SIDEBAR_PANEL, DEFAULT_SHOW_SIDEBAR_PANEL) is not False


def shared_connection_check_enabled(entry: ConfigEntry) -> bool:
    """The shared connection check is used only when the owner turns it on."""
    return entry.options.get(CONF_SHARED_CONNECTION_CHECK) is True


def firebase_alerts_enabled(entry: ConfigEntry) -> bool:
    """Firebase alerts are used only when the owner turns them on."""
    return entry.options.get(CONF_FIREBASE_ALERTS) is True


def removed_appliance_issue(entry_id: str, device_id: str) -> str:
    """The id of the repair for an appliance its account no longer lists."""
    return f"appliance_removed_{entry_id}_{device_id}"


def firebase_alerts_issue(entry_id: str) -> str:
    """The id of the repair for Firebase alerts that can't be set up."""
    return f"firebase_alerts_{entry_id}"


@callback
def async_delete_entry_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Drop every repair raised for an entry, once it is removed or disabled."""
    prefixes = (removed_appliance_issue(entry_id, ""), firebase_alerts_issue(entry_id))
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith(prefixes):
            ir.async_delete_issue(hass, DOMAIN, issue_id)


class SubZeroCoordinator(DataUpdateCoordinator[dict]):
    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: SubZeroClient,
        device_id: str,
        device: dict,
        read_failed: Callable[[SubZeroCoordinator], None],
    ):
        super().__init__(hass, _LOGGER, config_entry=entry, name=f"{DOMAIN} {device['name']}")
        # Watch checks run on their own timer, which each pushed state update restarts.
        self._unsub_check: CALLBACK_TYPE | None = None
        self._check_due: datetime | None = None
        self._check_job = HassJob(
            self._start_check, f"{DOMAIN} {device['name']} channel check", cancel_on_shutdown=True
        )
        self._unsub_alert_check: CALLBACK_TYPE | None = None
        self._alert_check_job = HassJob(
            self._start_alert_check,
            f"{DOMAIN} {device['name']} alert check",
            cancel_on_shutdown=True,
        )
        self._checks_stopped = False
        self._check_task: asyncio.Task | None = None
        # When the latest check reopened the channel, and the latest alert arrived.
        self._last_check: datetime | None = None
        self._alert_at: datetime | None = None
        # When the latest alert check started, in monotonic seconds.
        self._last_alert_check: float | None = None
        self._watch_until: datetime | None = None
        # Since when a door has reported open.
        self._door_opened: datetime | None = None
        # A silent check's record, when it started, and the connection it used, until
        # a snapshot shows whether its answer was only late.
        self._late_snapshot: tuple[dict, float, object] | None = None
        # Why push can't vouch for the state since a connection ended, until a pushed
        # snapshot, or a status read once the channel reopened, confirms it.
        self._unconfirmed: Exception | None = None
        # Meanwhile, the timer that makes the appliance unavailable PUSH_LOSS_GRACE
        # after its state was last confirmed.
        self._unsub_hold: CALLBACK_TYPE | None = None
        self._hold_job = HassJob(
            self._hold_ended, f"{DOMAIN} {device['name']} push hold", cancel_on_shutdown=True
        )
        # Whether the appliance accepted its update channel on the current connection.
        self._channel_open = False
        self.client = client
        self.data = {}
        self.entry = entry
        self.device_id = device_id
        self.device = dict(device)
        self._read_failed = read_failed
        self.unrecognized_keys: set[str] = set()
        # The zone of the appliance clock's last pushed time, for times without an offset.
        self.clock_zone: tzinfo | None = None
        self.push_stats: dict[str, int | str | None] = {
            "snapshots": 0,
            "updates": 0,
            "last_received": None,
            "check_reads": 0,
            "skipped_reads": 0,
            "missed_updates": 0,
            "channel_reopens": 0,
            "alert_checks": 0,
            "watch_checks": 0,
            "connection_checks": 0,
            "manual_checks": 0,
            "outage_reads": 0,
            "silent_channels": 0,
            "connection_renewals": 0,
        }
        # Per property, the checks that found a change push had not reported.
        self.unpushed_changes: dict[str, int] = {}
        # When recent silent reopens and renewals happened, to compare across appliances.
        self.silent_channel_times: deque[str] = deque(maxlen=RECENT_PUSH_EVENTS)
        self.connection_renewal_times: deque[str] = deque(maxlen=RECENT_PUSH_EVENTS)
        self.recent_checks: deque[dict] = deque(maxlen=RECENT_CHECKS)
        self._channel_snapshot: asyncio.Future[None] | None = None
        self._renewed = False
        # The cooking mode and temperature chosen for a remote start, by property.
        self.start_settings: dict[str, int] = {}
        self._command_lock = asyncio.Lock()
        self._unsettled = False
        self._state_lock = asyncio.Lock()
        self._read_updates: dict | None = None
        self._read_error: Exception | None = None
        self._channel_error: ApiError | None = None
        self._event_cutoff = dt_util.utcnow()
        # The source that first reported each recent event, by identity.
        self._event_sources: dict[tuple[datetime, int, int], str] = {}
        self._paired_events: set[tuple[datetime, int, int]] = set()
        self._event_listeners: list[Callable[[dict], None]] = []
        self._history_seen = False

    def _check_delay(self) -> timedelta | None:
        """Return how long the next watch check waits after a state update, or None.

        Push alone keeps state, except for a while after an alert and while a door
        reports open, when a silent channel would matter most. Turning off follow-up
        checks in Configure, or polling in the entry's system options, stops them.
        """
        if self.entry.pref_disable_polling or not follow_up_checks_enabled(self.entry):
            return None
        now = dt_util.utcnow()
        if any(self.data.get(key) is True for key in DOOR_KEYS):
            if self._door_opened is None:
                self._door_opened = now
        else:
            self._door_opened = None
        if (self._watch_until is not None and now < self._watch_until) or (
            self._door_opened is not None and now < self._door_opened + DOOR_WATCH
        ):
            return FOLLOW_UP_CHECK_INTERVAL
        return None

    @callback
    def _schedule_check(self, delay: timedelta | None = None) -> None:
        """Restart the watch check timer while the appliance is reporting.

        Recovery owns retries while an appliance is unavailable, including the
        wait a rate limit asks for.
        """
        self._cancel_check()
        if delay is None:
            delay = self._check_delay()
        if (
            delay is not None
            and self.last_update_success
            and not self._checks_stopped
            and not self.hass.is_stopping
        ):
            self._check_due = dt_util.utcnow() + delay
            self._unsub_check = async_call_later(self.hass, delay, self._check_job)

    @callback
    def _shorten_check(self) -> None:
        """Start the check timer, or bring it forward, but never postpone a check."""
        if (delay := self._check_delay()) is not None and (
            self._check_due is None or self._check_due > dt_util.utcnow() + delay
        ):
            self._schedule_check(delay)

    @callback
    def _cancel_check(self) -> None:
        if self._unsub_check is not None:
            self._unsub_check()
            self._unsub_check = None
        self._check_due = None

    @callback
    def _start_check(self, _now: datetime) -> None:
        self._unsub_check = None
        self._check_due = None
        if self.hass.is_stopping:
            return
        if self.check_running:
            # A push restarted the timer during a check that outlasted the interval.
            self._schedule_check()
            return
        self._start_check_task("watch")

    @property
    def check_running(self) -> bool:
        """Whether a channel check is under way."""
        return self._check_task is not None and not self._check_task.done()

    @property
    def last_check(self) -> datetime | None:
        """When the latest channel check started."""
        return self._last_check

    @property
    def channel_error(self) -> ApiError | None:
        """Why the appliance's update channel is closed, while it is."""
        return self._channel_error

    @callback
    def async_start_check(self, reason: str) -> asyncio.Task:
        """Start a channel check for `reason`, as `_async_check_and_read` lists them."""
        return self._start_check_task(reason)

    @callback
    def async_channel_failed(self, error: ApiError) -> None:
        """The appliance did not open its update channel, so it can't report."""
        self._read_error = error
        self._channel_error = error
        self._channel_open = False
        self.async_set_update_error(error)

    @callback
    def async_channel_opened(self) -> None:
        """The appliance accepted its update channel."""
        self._read_error = None
        self._channel_error = None
        self._channel_open = True

    @callback
    def async_push_failed(self, error: Exception) -> None:
        """Push stopped for every appliance, which also fails a status read under way."""
        self._read_error = error
        self.async_set_update_error(error)

    @property
    def push_current(self) -> bool:
        """Whether push keeps the appliance's state current."""
        return self.client.push_connected and self.last_update_success and self._unconfirmed is None

    @property
    def needs_outage_read(self) -> bool:
        """Whether a status read has to stand in for push to keep the state current."""
        if self._unconfirmed is None or (
            not self.last_update_success
            and isinstance(self.last_exception, ConfigEntryAuthFailed | InvalidAuth)
        ):
            return False
        if not self.client.push_connected:
            return True
        # Connected again. Once its channel opens, recovery restores an unavailable
        # appliance, and one whose channel failed waits for it to reopen.
        return self.last_update_success and self._channel_error is None

    @callback
    def async_connection_lost(self, error: Exception, *, hold: bool) -> None:
        """Push stopped for every appliance, as their channels closed with the connection.

        With `hold`, which a working connection's drop gives, an available appliance
        stays available for PUSH_LOSS_GRACE, and each status read that confirms its
        state meanwhile keeps it available longer. One already held stays held.
        """
        # Remote Ready may end and return unseen while push is down.
        self.start_settings = {}
        # A channel error belonged to the connection that ended, so status reads can
        # restore the appliance until the next connection opens its channel.
        self._channel_error = None
        self._channel_open = False
        self._unconfirmed = error
        if not self.data:
            # Before the first state nothing can go stale, and setup reads the state.
            return
        if self.last_update_success and (hold or self._unsub_hold is not None):
            if self._unsub_hold is None:
                self._start_hold()
            # The live reporting sensor shows that the connection is down.
            self.async_update_listeners()
        else:
            self.async_set_update_error(error)

    @callback
    def _start_hold(self) -> None:
        self._cancel_hold()
        self._unsub_hold = async_call_later(self.hass, PUSH_LOSS_GRACE, self._hold_job)

    @callback
    def _cancel_hold(self) -> None:
        if self._unsub_hold is not None:
            self._unsub_hold()
            self._unsub_hold = None

    @callback
    def _hold_ended(self, _now: datetime) -> None:
        self._unsub_hold = None
        if self._unconfirmed is None or not self.last_update_success:
            return
        if self.client.push_connected and self._channel_open:
            # Its channel opened again, so updates arrive from here.
            self._push_confirmed()
            self.async_update_listeners()
            return
        self.async_set_update_error(self._unconfirmed)

    @callback
    def _push_confirmed(self) -> None:
        self._unconfirmed = None
        self._cancel_hold()

    @callback
    def _read_confirmed(self) -> None:
        """Count a status read's state as current, though push couldn't confirm it."""
        if self._unconfirmed is None:
            return
        if self.client.push_connected and self._channel_open:
            # Its channel opened again, and the read caught up on what push missed.
            self._push_confirmed()
        else:
            self._start_hold()

    async def async_outage_read(self) -> None:
        """Read status in place of push, which keeps the appliance available."""
        self.push_stats["outage_reads"] += 1
        await self._async_refresh_for("outage")

    @callback
    def _start_check_task(self, reason: str) -> asyncio.Task:
        # In the background, so waiting for Home Assistant to settle does not wait
        # for a snapshot.
        self._check_task = self.entry.async_create_background_task(
            self.hass, self._async_run_check(reason), f"{self.name} - channel check"
        )
        return self._check_task

    @callback
    def _schedule_alert_check(self) -> None:
        """Check push soon after a new alert, then keep watching it for a while.

        State often changes again soon after an alert, as a door closes, a timer is
        dismissed, or a cycle moves on, which a silent channel would leave out.
        """
        if self._checks_stopped or self.hass.is_stopping:
            return
        now = dt_util.utcnow()
        self._alert_at = now
        self._watch_until = now + ALERT_WATCH
        self._shorten_check()
        if self._unsub_alert_check is not None:
            return
        delay = ALERT_CHECK_DELAY
        if self._last_alert_check is not None:
            # Monotonic, so a clock set back doesn't hold alert checks off.
            delay = max(
                delay,
                self._last_alert_check + ALERT_CHECK_INTERVAL.total_seconds() - time.monotonic(),
            )
        self._unsub_alert_check = async_call_later(self.hass, delay, self._alert_check_job)

    @callback
    def _start_alert_check(self, _now: datetime) -> None:
        self._unsub_alert_check = None
        if self.hass.is_stopping or self._checks_stopped:
            return
        if (
            self._last_check is not None
            and self._alert_at is not None
            and self._last_check >= self._alert_at
        ):
            # A check that started after the latest alert already covers it.
            return
        if self.check_running:
            # It started before the alert, so the alert check follows it.
            self._unsub_alert_check = async_call_later(
                self.hass, ALERT_CHECK_DELAY, self._alert_check_job
            )
            return
        self._last_alert_check = time.monotonic()
        self._start_check_task("alert")

    async def async_check_now(self) -> None:
        """Reopen the channel and wait for its snapshot, or read status, for current state.

        Joins a check that is already running. The check finishes even if the
        caller is cancelled.
        """
        task = self._check_task if self.check_running else self._start_check_task("manual")
        await _await_unless_unloaded(task)

    async def async_shutdown(self) -> None:
        self._checks_stopped = True
        self._cancel_check()
        self._cancel_hold()
        if self._unsub_alert_check is not None:
            self._unsub_alert_check()
            self._unsub_alert_check = None
        await super().async_shutdown()

    async def _async_run_check(self, reason: str) -> None:
        try:
            await self._async_check_and_read(reason)
        except Exception:
            _LOGGER.exception("Checking %s failed unexpectedly", self.device["name"])
        finally:
            # A state update normally restarts the timer; one that never came
            # must not end the checks.
            if self._unsub_check is None:
                self._schedule_check()

    async def _async_check_and_read(self, reason: str) -> None:
        """Check push, and read status if the channel stays silent.

        `reason` is "alert", "watch" (after an alert or while a door is open),
        "connection" (the shared connection check), or "manual" (the refresh action).
        """
        snapshots = self.push_stats["snapshots"]
        self.push_stats[f"{reason}_checks"] += 1
        record = {"time": None, "reason": reason, "result": None}
        self.recent_checks.append(record)
        answered = await self._async_check_channel(record)
        if answered:
            # The pushed snapshot refreshed state and restarted the timer.
            self._renewed = False
            return
        skipped = self.push_stats["skipped_reads"]
        # With push down, the read stands in for it as an outage read does, so what it
        # finds isn't something push missed.
        await self._async_refresh_for("outage" if record["result"] == "disconnected" else "check")
        if (
            answered is False
            and self.last_update_success
            # A rate limit would fail the new connection, for every appliance.
            and self.push_stats["skipped_reads"] == skipped
            # A snapshot that arrived after the wait shows that push still works.
            and self.push_stats["snapshots"] == snapshots
            and not self._renewed
        ):
            # The appliance answers status reads, but its channel pushed nothing.
            # Renewing the connection reopens every channel. Once per silent spell,
            # in case this appliance never answers a reopen.
            self._renewed = True
            record["renewed"] = True
            self.push_stats["connection_renewals"] += 1
            self.connection_renewal_times.append(dt_util.utcnow().isoformat())
            _LOGGER.debug("Renewing push because %s stopped answering", self.device["name"])
            self.client.renew_connection()

    async def _async_check_channel(self, record: dict) -> bool | None:
        """Reopen the update channel and wait for the snapshot the appliance pushes.

        The app reopens every channel each time it returns to the foreground and
        never keeps one open longer, so a channel open for hours may have stopped.
        The snapshot serves as the check's status read. Returns None when the
        reopen fails, and False when no snapshot arrives. `record` gets the time,
        result, and how long the snapshot took.
        """
        async with self._state_lock:
            self._late_snapshot = None
            self._last_check = dt_util.utcnow()
            record["time"] = self._last_check.isoformat()
            if not self.client.push_connected:
                # No snapshot can arrive until push reconnects, which reopens every
                # channel anyway. The status read that follows answers instead.
                record["result"] = "disconnected"
                return None
            self._channel_snapshot = self.hass.loop.create_future()
            self.push_stats["channel_reopens"] += 1
            connection = self.client.connections
            started = time.monotonic()
            _LOGGER.debug("Reopening the update channel for %s", self.device["name"])
            try:
                await self.client.open_channel(self.device_id)
                async with asyncio.timeout(SNAPSHOT_TIMEOUT):
                    await self._channel_snapshot
            except (ApiError, InvalidAuth) as error:
                # The status read that follows reports the error.
                record["result"] = "failed"
                _LOGGER.debug(
                    "Could not reopen the update channel for %s: %s", self.device["name"], error
                )
                return None
            except TimeoutError:
                record["result"] = "silent"
                # A snapshot that still comes on this connection shows push was
                # late, not stopped.
                self._late_snapshot = (record, started, connection)
                self.push_stats["silent_channels"] += 1
                self.silent_channel_times.append(dt_util.utcnow().isoformat())
                _LOGGER.debug(
                    "%s pushed no snapshot after its channel reopened", self.device["name"]
                )
                return False
            finally:
                self._channel_snapshot = None
        record["result"] = "answered"
        record["snapshot_seconds"] = round(time.monotonic() - started, 1)
        return True

    @property
    def start_state(self) -> dict:
        """Reported state with the cooking mode and temperature kept for a remote start."""
        return {**self.data, **self.start_settings}

    @callback
    def async_update_listeners(self) -> None:
        # Every change of state, pushed or read, comes through here. A start's choices
        # are kept only while the oven is seen to stay idle in Remote Ready.
        if self.start_settings:
            self.start_settings = {
                key: value
                for key, value in self.start_settings.items()
                if self.last_update_success and held_for_start(self.data, key)
            }
        super().async_update_listeners()

    @callback
    def async_set_update_error(self, error: Exception) -> None:
        self._cancel_check()
        self._cancel_hold()
        self.start_settings = {}
        super().async_set_update_error(error)

    @callback
    def async_set_updated_data(self, data: dict) -> None:
        if not self.last_update_success:
            # A status read that ends an outage logs "Fetching … data recovered", while
            # pushed state that does logged nothing.
            _LOGGER.info("%s is available again", self.device["name"])
            # State that returns after a gap can't show the oven stayed in Remote Ready.
            self.start_settings = {}
        super().async_set_updated_data(data)
        self._schedule_check()

    @callback
    def async_add_event_listener(self, listener: Callable[[dict], None]) -> Callable[[], None]:
        self._event_listeners.append(listener)
        return lambda: self._event_listeners.remove(listener)

    @callback
    def _process_events(self, properties: dict, *, history: bool) -> None:
        # The first snapshot or status read only sets the baseline, so an
        # appliance clock running ahead cannot replay events from before loading.
        deliver = self._history_seen or not history
        self._history_seen |= history
        events = []
        for record in notification_records(properties):
            timestamp = appliance_datetime(record["timestamp"], self.clock_zone)
            if timestamp is not None:
                events.append((timestamp, record["notif_seq"], record["notif_type"]))
        for identity in sorted(events):
            self.async_receive_event(
                *identity, deliver=deliver, source="history" if history else "channel"
            )

    @callback
    def async_receive_event(
        self,
        timestamp: datetime,
        sequence: int,
        code: int,
        *,
        deliver: bool = True,
        source: str = "channel",
    ) -> bool:
        """Deliver a new event; return whether listeners received it.

        A new event from Firebase or the channel also starts a channel check. One
        found in a snapshot or status read came with up-to-date state.
        """
        identity = (timestamp, sequence, code)
        if timestamp < self._event_cutoff:
            return False
        if (known := self._event_sources.get(identity)) is not None:
            # A status history copy of a channel event is the same delivery, which
            # must stay open to its Firebase copy.
            if (known == "firebase") != (source == "firebase"):
                self._paired_events.add(identity)
            return False
        counterparts = {"channel", "history"} if source == "firebase" else {"firebase"}
        window = (
            SEQUENCE_ZERO_COPY_WINDOW
            if source == "channel" and sequence == 0
            else timedelta(minutes=5)
        )
        counterpart = min(
            (
                old
                for old, old_source in self._event_sources.items()
                if old_source in counterparts
                and old not in self._paired_events
                and old[1:] == (sequence, code)
                and abs(old[0] - timestamp) <= window
            ),
            key=lambda old: abs(old[0] - timestamp),
            default=None,
        )
        self._event_sources[identity] = source
        if counterpart is not None:
            self._paired_events.update((counterpart, identity))
        if len(self._event_sources) > MAX_EVENT_HISTORY:
            oldest = min(self._event_sources)
            del self._event_sources[oldest]
            self._paired_events.discard(oldest)
            self._event_cutoff = max(self._event_cutoff, oldest[0] + timedelta(microseconds=1))
        # Each copy, whichever source reports it first, fires the event once.
        if counterpart is not None or not deliver:
            return False
        event = {
            "code": code,
            "sequence": sequence,
            "appliance_timestamp": timestamp.isoformat(),
        }
        for listener in self._event_listeners:
            listener(event)
        if source != "history":
            self._schedule_alert_check()
        return True

    @property
    def device_fields(self) -> dict[str, Any]:
        """The appliance's device registry details, as keyword arguments.

        A plain dict, since Home Assistant 2026.12 deprecates using DeviceInfo as one.
        """
        fields: dict[str, Any] = {
            "identifiers": {(DOMAIN, self.device_id)},
            "name": self.device["name"],
        }
        if not self.data.get("appliance_model"):
            # Until the appliance reports, keep the details the registry saved from
            # its last status rather than clearing them.
            return fields
        version = self.data.get("version")
        serial = self.data.get("appliance_serial")
        fields["manufacturer"] = appliance_brand(self.data)
        fields["model"] = self.data["appliance_model"]
        fields["serial_number"] = serial if isinstance(serial, str) else None
        fields["sw_version"] = version.get("fw") if isinstance(version, dict) else None
        return fields

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(**self.device_fields)

    @asynccontextmanager
    async def _command(self, properties: dict | None = None) -> AsyncIterator[None]:
        """Serialize commands.

        A cancelled command can still change the appliance after the last read, so
        the next command reads state before deciding what to write. `properties`
        are the writes a command makes, if they are all it does.
        """
        async with self._command_lock:
            if self._unsettled:
                await self.async_refresh()
                self._unsettled = False
            if sabbath_enabled(self.data) and not (
                properties and all(sabbath_allows(key, value) for key, value in properties.items())
            ):
                # Like the appliance, which accepts nothing but turning Sabbath mode off.
                raise ServiceValidationError(SABBATH_LOCKED)
            try:
                yield
            except asyncio.CancelledError:
                self._unsettled = True
                raise

    async def async_set_properties(self, properties: dict, *, force: bool = False) -> None:
        """Serialize writes and confirm their result from appliance state.

        Forced writes go out even when the appliance already reports the value,
        which is how the app starts ovens and cancels wash cycles. A value the appliance already reports
        is re-sent as is, without the checks a change needs.
        """
        async with self._command(properties):
            await self._async_write(dict(properties), force=force)

    async def async_start(self, key: str, temperature: int | None = None) -> None:
        """Start with the app's writes, from the state left by earlier commands."""
        async with self._command():
            if self.data.get(key) is True:
                prefix = key.removesuffix("_unit_on")
                properties = {} if temperature is None else {f"{prefix}_set_temp": temperature}
                await self._async_write({**properties, key: True})
            else:
                await self._async_write(
                    start_properties(self.start_state, key, temperature), force=True, start=True
                )

    async def async_cancel_wash(self) -> None:
        async with self._command():
            if not self.last_update_success:
                raise ServiceValidationError("The appliance is unavailable.")
            if not wash_cancel_enabled(self.data):
                raise ServiceValidationError("There is no wash cycle to cancel.")
            # Like the app, cancel even when the cycle already reports off, as it
            # may during a delayed start.
            await self._async_write({"wash_cycle_on": False}, force=True)

    async def async_dismiss_timer(self, key: str, *, running: bool = False) -> None:
        """Clear a finished timer, or stop one that was running when asked.

        A timer that was finished when asked is not stopped if it restarts first.
        """
        async with self._command():
            if not self.last_update_success:
                raise ServiceValidationError("The appliance is unavailable.")
            prefix = KITCHEN_TIMERS[key]
            if self.data.get(f"{prefix}_complete") is not True and not (
                running and self.data.get(f"{prefix}_active") is True
            ):
                raise ServiceValidationError(
                    "The kitchen timer is not running."
                    if running
                    else "The kitchen timer has not finished."
                )
            # Like the app's Cancel and "Tap to Dismiss", writing 0 stops a running timer
            # or clears a finished one.
            await self._async_write({key: 0})

    async def _async_write(
        self, properties: dict, *, force: bool = False, start: bool = False
    ) -> None:
        if not self.last_update_success:
            raise ServiceValidationError("The appliance is unavailable.")
        unit = self.device.get("temperature_unit")
        if properties and not force and all(held_for_start(self.data, key) for key in properties):
            self._hold_for_start(properties)
            return
        now = dt_util.utcnow()
        changes = {
            key: value
            for key, value in properties.items()
            if not (force and control_matches(self.data, key, value, now, self.clock_zone))
        }
        # A start's cooking mode and temperature that are still to be sent. Its power
        # write is left out, so every check still reads whether the oven reports ready.
        pending = {
            key: value
            for key, value in properties.items()
            if start and key.endswith(("_cook_mode", "_set_temp"))
        }
        if changes or not force:
            validate_control_properties(self.data, unit, changes, pending)
        requested_at = {}
        try:
            for key, value in properties.items():
                pending.pop(key, None)
                if not self.last_update_success:
                    raise ServiceValidationError("The appliance is unavailable.")
                requested_at[key] = dt_util.utcnow()
                if (
                    force
                    or (
                        key in KITCHEN_TIMERS
                        # Setting a finished timer to 0 clears it, as the app does.
                        and (value > 0 or self.data.get(f"{KITCHEN_TIMERS[key]}_complete") is True)
                    )
                    or not control_matches(
                        self.data, key, value, requested_at[key], self.clock_zone
                    )
                ):
                    requested_at[key] = await self._async_set_property(
                        key, value, resend=key not in changes, pending=pending
                    )
            if not self.last_update_success or any(
                not control_matches(self.data, key, value, requested_at[key], self.clock_zone)
                for key, value in properties.items()
            ):
                raise HomeAssistantError("The appliance did not confirm the requested setting.")
        except InvalidAuth as error:
            self.entry.async_start_reauth(self.hass)
            raise HomeAssistantError("Sign in to Sub-Zero again to change settings.") from error
        except ApiError as error:
            raise HomeAssistantError(str(error)) from error

    @callback
    def _hold_for_start(self, properties: dict) -> None:
        """Keep a cooking mode or temperature for the remote start instead of sending it.

        An oven idle in Remote Ready drops a cooking mode sent on its own, so like the
        app's start dialog the choice waits for the start, which sends it.
        """
        if self._channel_error is not None or not self.push_current:
            # Remote Ready could end and return unseen before the start.
            raise ServiceValidationError(
                "Home Assistant is reconnecting to the appliance; try again."
            )
        validate_control_properties(
            self.start_state, self.device.get("temperature_unit"), properties
        )
        held = {**self.start_settings, **properties}
        for key in properties:
            if key.endswith("_cook_mode"):
                # The climate entity offers a temperature only once there is one.
                setpoint = key.replace("cook_mode", "set_temp")
                held[setpoint] = start_temperature(
                    {**self.data, key: held[key]}, setpoint, held.get(setpoint)
                )
        self.start_settings = {key: value for key, value in held.items() if value is not None}
        self.async_update_listeners()

    async def async_reset_air_filter(self) -> None:
        async with self._command():
            if not self.last_update_success:
                raise ServiceValidationError("The appliance is unavailable.")
            if "air_filter_pct_remaining" not in self.data:
                raise ServiceValidationError("The appliance does not report an air filter.")
            if not supports_air_filter_reset(self.data):
                # Like the app, which shows the appliance's own reset steps instead.
                raise ServiceValidationError("Reset this appliance's air filter at the appliance.")
            try:
                await self.client.reset_air_filter(self.device_id)
            except InvalidAuth as error:
                self.entry.async_start_reauth(self.hass)
                raise HomeAssistantError(
                    "Sign in to Sub-Zero again to reset the air filter."
                ) from error
            except ApiError as error:
                raise HomeAssistantError(str(error)) from error
            await self.async_refresh()

    async def async_set_ice_mode(self, mode: str) -> None:
        async with self._command():
            if not self.last_update_success:
                raise ServiceValidationError("The appliance is unavailable.")
            properties = ice_mode_properties(self.data, mode)
            try:
                for key, value in properties.items():
                    await self._async_set_property(key, value)
            except InvalidAuth as error:
                self.entry.async_start_reauth(self.hass)
                raise HomeAssistantError("Sign in to Sub-Zero again to change settings.") from error
            except ApiError as error:
                raise HomeAssistantError(str(error)) from error
            if ice_mode(self.data) != mode:
                raise HomeAssistantError("The appliance did not confirm the requested ice mode.")

    async def _async_set_property(
        self, key: str, value: bool | int, *, resend: bool = False, pending: dict | None = None
    ) -> datetime:
        last_error = None
        for attempt in range(3):
            if not self.last_update_success:
                if attempt:
                    break
                raise ServiceValidationError("The appliance is unavailable.")
            requested_at = dt_util.utcnow()
            matched = control_matches(self.data, key, value, requested_at, self.clock_zone)
            if not resend or not matched:
                validate_control_properties(
                    self.data, self.device.get("temperature_unit"), {key: value}, pending
                )
            confirmed = asyncio.Event()
            acknowledged = False

            @callback
            def confirm() -> None:
                if self.last_update_success and control_matches(
                    self.data, key, value, requested_at, self.clock_zone
                ):
                    confirmed.set()
                else:
                    confirmed.clear()

            remove_listener = self.async_add_listener(confirm)
            try:
                try:
                    async with asyncio.timeout(CONTROL_CONFIRM_TIMEOUT):
                        try:
                            await self.client.set_property(self.device_id, key, value)
                        except RateLimited:
                            raise
                        except ApiError as error:
                            if error.status in (401, 403):
                                # Refused with a renewed token, so a resend would be too.
                                raise
                            last_error = error
                        else:
                            acknowledged = True
                            if key not in KITCHEN_TIMERS:
                                confirm()
                            await asyncio.wait_for(confirmed.wait(), CONTROL_PUSH_TIMEOUT)
                except TimeoutError:
                    pass
                if matched and not acknowledged:
                    # A value that already matched cannot confirm a write that
                    # failed or went unanswered.
                    continue
                if not confirmed.is_set():
                    # A status read cancelled by the deadline would leave the
                    # appliance marked as failed, so it runs afterwards.
                    await self.async_refresh()
                    confirm()
                if confirmed.is_set():
                    return requested_at
            finally:
                remove_listener()
        message = "The appliance did not confirm the requested setting."
        if last_error is not None:
            message += f" Last command error: {last_error}"
        raise HomeAssistantError(message) from last_error

    async def async_set_ice_delay(
        self,
        duration: int = 0,
        start_offset: int = 0,
        recurring: bool = False,
        *,
        end_current: bool = False,
    ) -> None:
        async with self._command():
            if not self.last_update_success:
                raise ServiceValidationError("The appliance is unavailable.")
            if not is_ice_maker(self.data) or not ICE_DELAY_KEYS.issubset(self.data):
                raise ServiceValidationError("The appliance does not report ice delay settings.")
            try:
                validate_ice_delay(duration, start_offset, recurring)
            except ValueError as error:
                raise ServiceValidationError(str(error)) from error
            if end_current and self.data.get("delay_active") is not True:
                raise ServiceValidationError("There is no active ice delay to end.")
            try:
                if end_current:
                    await self.client.exit_ice_delay(self.device_id)
                else:
                    await self.client.set_ice_delay(
                        self.device_id, duration, start_offset, recurring
                    )
            except InvalidAuth as error:
                self.entry.async_start_reauth(self.hass)
                raise HomeAssistantError("Sign in to Sub-Zero again to change settings.") from error
            except RateLimited as error:
                raise HomeAssistantError(str(error)) from error
            except ApiError as error:
                if error.status not in (401, 403):
                    # It may have been applied though the answer was lost.
                    await self.async_refresh()
                raise HomeAssistantError(str(error)) from error
            await self.async_refresh()

    async def async_refresh(self) -> None:
        """Finish reading status even if the caller is cancelled."""
        await _await_unless_unloaded(
            self.entry.async_create_background_task(
                self.hass, super().async_refresh(), "Sub-Zero status read"
            )
        )

    async def async_request_refresh(self) -> None:
        """Finish a requested status read even if the caller is cancelled."""
        await _await_unless_unloaded(
            self.entry.async_create_background_task(
                self.hass, super().async_request_refresh(), "Sub-Zero status request"
            )
        )

    async def _async_refresh_for(self, reason: str) -> None:
        # The status read runs in a task created here, which copies the reason.
        token = _read_reason.set(reason)
        try:
            await self.async_refresh()
        finally:
            _read_reason.reset(token)

    @callback
    def _async_refresh_finished(self) -> None:
        if self.last_update_success:
            # A status read shows nothing about push, so it never postpones a
            # check, but a door it finds open can bring one forward.
            self._shorten_check()
        else:
            self._cancel_check()
            self._cancel_hold()
            self._read_failed(self)

    async def _async_update_data(self) -> dict:
        reason = _read_reason.get()
        _read_reason.set(None)
        async with self._state_lock:
            self._read_updates = {}
            self._read_error = None
            try:
                try:
                    data = await self.client.state(self.device_id)
                except ApiError:
                    model = self._read_updates.get("appliance_model")
                    if not isinstance(model, str) or not model:
                        raise
                    data = self.data
                if error := self._read_error or self._channel_error:
                    raise error
                if reason == "check":
                    self._check_missed_updates(data, self._read_updates)
                self._note_unrecognized(data.keys())
                if "notifs" in data:
                    data = {**data, "notifs": notification_records(data)}
                    self._process_events(data, history=True)
                model = self._read_updates.get("appliance_model")
                if isinstance(model, str) and model and model != data.get("appliance_model"):
                    data = {}
                data = {
                    **{key: value for key, value in data.items() if key in STATE_KEYS},
                    **self._read_updates,
                }
                self._read_confirmed()
                return self._discard_excluded(data)
            except InvalidAuth as error:
                raise ConfigEntryAuthFailed(str(error)) from error
            except RateLimited as error:
                if reason is not None and self.last_update_success:
                    # Push keeps the appliance current, so a rate limit only skips
                    # a check's read.
                    self.push_stats["skipped_reads"] += 1
                    _LOGGER.debug("Skipping a rate-limited status read for %s", self.device["name"])
                    return self.data
                raise UpdateFailed(str(error), retry_after=error.retry_after) from error
            except ApiError as error:
                raise UpdateFailed(str(error)) from error
            finally:
                self._read_updates = None
                self._read_error = None

    def _note_unrecognized(self, keys: Collection[str]) -> None:
        """Remember property keys the integration doesn't use, for diagnostics."""
        room = MAX_UNRECOGNIZED_KEYS - len(self.unrecognized_keys)
        if room > 0:
            new = {
                key
                for key in keys
                if key not in STATE_KEYS
                and key not in self.unrecognized_keys
                and len(key) <= MAX_UNRECOGNIZED_KEY_LENGTH
            }
            self.unrecognized_keys.update(sorted(new)[:room])

    def _check_missed_updates(self, data: dict, pushed: Collection[str] = ()) -> None:
        """Note changes, and door changes in particular, a check found before push.

        `pushed` holds the properties push reported while the read was running.
        """
        self.push_stats["check_reads"] += 1
        compared = (data.keys() & self.data.keys()).difference(UNCOMPARED_READ_KEYS, pushed)
        unpushed = sorted(key for key in compared if data[key] != self.data[key])
        for key in unpushed:
            self.unpushed_changes[key] = self.unpushed_changes.get(key, 0) + 1
        if unpushed:
            _LOGGER.debug(
                "A status read found changes push had not reported for %s: %s",
                self.device["name"],
                ", ".join(unpushed),
            )
        missed = sorted(
            key
            for key in DOOR_KEYS.difference(pushed)
            if type(data.get(key)) is bool
            and type(self.data.get(key)) is bool
            and data[key] != self.data[key]
        )
        if missed:
            _LOGGER.debug("Push did not report %s for %s", ", ".join(missed), self.device["name"])
            self.push_stats["missed_updates"] += 1

    def _discard_excluded(self, data: dict) -> dict:
        """Drop the properties the app discards for the appliance type.

        Like the app, a response without a usable type keeps the type already
        known for the same appliance model.
        """
        if (
            appliance_type(data) is None
            and appliance_type(self.data) is not None
            and data.get("appliance_model") == self.data.get("appliance_model")
        ):
            data = {**data, "appliance_type": self.data["appliance_type"]}
        excluded = excluded_properties(data)
        return {key: value for key, value in data.items() if key not in excluded}

    async def async_recover(self) -> None:
        """Restore unavailable state while the appliance is reporting again."""
        backoff = RECONNECT_DELAY
        while not self.last_update_success:
            _LOGGER.debug("Refreshing %s to recover appliance state", self.device["name"])
            try:
                data = await self._async_update_data()
            except ConfigEntryAuthFailed as error:
                self.async_set_update_error(error)
                self.entry.async_start_reauth(self.hass)
                return
            except Exception as error:
                if self.last_update_success:
                    return
                if not isinstance(error, UpdateFailed):
                    _LOGGER.exception("Sub-Zero state recovery failed unexpectedly")
                self.async_set_update_error(error)
                retry_after = (error.retry_after or 0) if isinstance(error, UpdateFailed) else 0
            else:
                if not self.last_update_success:
                    self.async_set_updated_data(data)
                return
            await asyncio.sleep(max(backoff, retry_after) + random.uniform(0, 5))
            backoff = min(backoff * 2, MAX_RECONNECT_DELAY)

    @callback
    def apply_update(self, update: StateUpdate) -> None:
        self._note_unrecognized(update.properties.keys())
        if zone := clock_zone(update.properties.get("time")):
            self.clock_zone = zone
        properties = {key: value for key, value in update.properties.items() if key in STATE_KEYS}
        if "appliance_type" in properties and appliance_type(properties) is None:
            # Like the app, an unusable type does not replace the known one.
            del properties["appliance_type"]
        if "notifs" in properties:
            properties["notifs"] = notification_records(properties)
            self._process_events(properties, history=update.full)
        if properties:
            self._read_error = None
            self._channel_error = None
            if update.full:
                self._push_confirmed()
            else:
                # A pushed change ends a silent spell, so a later one may renew again.
                self._renewed = False
            snapshot = self._channel_snapshot
            if update.full and snapshot is not None and not snapshot.done():
                # Compare before the merge. State already holds what push reported.
                self._check_missed_updates(properties)
                snapshot.set_result(None)
            if update.full and (late := self._late_snapshot) is not None:
                self._late_snapshot = None
                record, started, connection = late
                if connection == self.client.connections:
                    # The silent check's snapshot, after it gave up waiting. A snapshot
                    # on a renewed connection answers that connection's reopen instead.
                    record["late_snapshot_seconds"] = round(time.monotonic() - started, 1)
            if self._read_updates is not None:
                if update.full and properties["appliance_model"] != self.data.get(
                    "appliance_model"
                ):
                    self._read_updates.clear()
                self._read_updates.update(properties)
        self.push_stats["snapshots" if update.full else "updates"] += 1
        self.push_stats["last_received"] = dt_util.utcnow().isoformat()
        _LOGGER.debug(
            "%s %s: %s",
            self.device["name"],
            "snapshot" if update.full else "update",
            {
                key: value
                for key, value in properties.items()
                if key not in PRIVATE_KEYS and not isinstance(value, dict | list)
            },
        )
        if not self.last_update_success and not update.full:
            return
        replace = update.full and (
            not self.last_update_success
            or properties.get("appliance_model") != self.data.get("appliance_model")
        )
        updated = self._discard_excluded(properties if replace else {**self.data, **properties})
        if (
            update.full
            or updated != self.data
            or any(type(value) is not type(self.data.get(key)) for key, value in updated.items())
            or not self.last_update_success
        ):
            self.async_set_updated_data(updated)


class SubZeroFaultsCoordinator(DataUpdateCoordinator[list[ApplianceFault]]):
    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: SubZeroClient,
        appliance: SubZeroCoordinator,
        metadata: dict[tuple[str, str], dict | None],
    ):
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {appliance.device['name']} faults",
            update_interval=timedelta(minutes=30),
        )
        self.client = client
        self.appliance = appliance
        self._metadata = metadata
        self._service_required: bool | None = None
        # Alerts that come together, such as a fault and its service-required alert,
        # share one read.
        self._refresh_soon = Debouncer(
            hass,
            _LOGGER,
            cooldown=FAULT_REFRESH_DELAY,
            immediate=False,
            function=self._async_refresh_if_polling,
        )
        entry.async_on_unload(self._refresh_soon.async_shutdown)
        entry.async_on_unload(appliance.async_add_event_listener(self._event_received))
        entry.async_on_unload(appliance.async_add_listener(self._state_updated))

    @callback
    def _event_received(self, event: dict) -> None:
        if event["code"] in FAULT_EVENT_CODES:
            self._refresh_soon.async_schedule_call()

    @callback
    def _state_updated(self) -> None:
        # Listeners also hear of an error before the first state.
        required = (self.appliance.data or {}).get("service_required")
        if isinstance(required, bool):
            if self._service_required is not None and required != self._service_required:
                self._refresh_soon.async_schedule_call()
            self._service_required = required

    async def _async_refresh_if_polling(self) -> None:
        # Like the 30-minute refresh, which Home Assistant skips without polling.
        if not self.config_entry.pref_disable_polling:
            await self.async_refresh()

    def series_name(self) -> str | None:
        parts = appliance_type(self.appliance.data)
        if parts is None:
            return None
        return FAULT_METADATA_APPLIES_TO_BY_SERIES.get(parts[1])

    def metadata(self, code: str | None) -> dict | None:
        series = self.series_name()
        if not code or not series:
            return None
        return self._metadata.get((code, series))

    async def _async_update_data(self) -> list[ApplianceFault]:
        try:
            faults = await self.client.appliance_faults(self.appliance.device_id)
        except InvalidAuth as error:
            raise ConfigEntryAuthFailed(str(error)) from error
        except RateLimited as error:
            raise UpdateFailed(str(error), retry_after=error.retry_after) from error
        except ApiError as error:
            raise UpdateFailed(str(error)) from error
        series = self.series_name()
        if series is not None:
            for fault in faults:
                key = (fault.code, series)
                if fault.active and fault.code and key not in self._metadata:
                    metadata = await self.client.fault_metadata(fault.code, series)
                    if isinstance(metadata, dict):
                        self._metadata[key] = metadata
        return faults


class SubZeroAccount:
    """Share account tokens and one notification stream across selected appliances."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: SubZeroClient):
        self.hass = hass
        self.entry = entry
        self.client = client
        self.coordinators = {
            device_id: SubZeroCoordinator(hass, entry, client, device_id, device, self._read_failed)
            for device_id, device in selected_devices(entry).items()
        }
        self._fault_metadata: dict[tuple[str, str], dict] = {}
        self.fault_coordinators = {
            device_id: SubZeroFaultsCoordinator(
                hass, entry, client, coordinator, self._fault_metadata
            )
            for device_id, coordinator in self.coordinators.items()
        }
        self._initial_states = {device_id: asyncio.Event() for device_id in self.coordinators}
        self._recoveries: dict[str, asyncio.Task] = {}
        # Why push failed last.
        self._push_error: Exception | None = None
        # When a working connection dropped, until a new one delivers.
        self._push_lost_at: float | None = None
        # The timer for the status reads that stand in for push while it can't confirm
        # every appliance's state, and the reads under way.
        self._unsub_outage_reads: CALLBACK_TYPE | None = None
        self._outage_reads_job = HassJob(
            self._start_outage_reads, f"{DOMAIN} outage status reads", cancel_on_shutdown=True
        )
        self._outage_reads: dict[str, asyncio.Task] = {}
        # Sub-Zero refused the sign-in, so status reads would only be refused too.
        self._sign_in_failed = False
        self._unsub_connection_check: CALLBACK_TYPE | None = None
        self._connection_check_job = HassJob(
            self._start_connection_check, f"{DOMAIN} connection check", cancel_on_shutdown=True
        )

    @callback
    def _schedule_connection_check(self, delay: timedelta | None = None) -> None:
        self._cancel_connection_check()
        self._unsub_connection_check = async_call_later(
            self.hass, delay or CONNECTION_CHECK_INTERVAL, self._connection_check_job
        )

    @callback
    def _cancel_connection_check(self) -> None:
        if self._unsub_connection_check is not None:
            self._unsub_connection_check()
            self._unsub_connection_check = None

    @callback
    def _start_connection_check(self, _now: datetime) -> None:
        """Check one channel once the connection goes an interval without a message.

        Silence has always hit every appliance at once, so a channel that answers
        shows that push works for all of them. Each check takes the available
        appliance checked least recently.
        """
        self._unsub_connection_check = None
        if self.hass.is_stopping or self.entry.pref_disable_polling:
            return
        if (received := self.client.last_message_at) is not None:
            # Monotonic, so a clock set back doesn't hold the check off.
            wait = received + CONNECTION_CHECK_INTERVAL.total_seconds() - time.monotonic()
            if wait > 0:
                # A message shows the connection delivers, so the wait starts from it.
                self._schedule_connection_check(timedelta(seconds=wait))
                return
        self._schedule_connection_check()
        if not self.client.push_connected:
            # Reconnecting reopens every channel.
            return
        coordinators = list(self.coordinators.values())
        if any(coordinator.check_running for coordinator in coordinators):
            # A check that is already running shows the same.
            return
        available = [coordinator for coordinator in coordinators if coordinator.last_update_success]
        if available:
            coordinator = min(
                available,
                key=lambda coordinator: (
                    coordinator.last_check or datetime.min.replace(tzinfo=dt_util.UTC)
                ),
            )
            coordinator.async_start_check("connection")

    async def async_setup(self) -> None:
        if not self.coordinators:
            # With nothing selected, no repair about a removed appliance applies.
            self.report_removed_appliances(set())
            return
        metadata_error: ApiError | None = None
        try:
            appliances = await self.client.appliances()
        except InvalidAuth as error:
            raise ConfigEntryAuthFailed(str(error)) from error
        except RateLimited as error:
            raise ConfigEntryNotReady(str(error)) from error
        except ApiError as error:
            metadata_error = error
        else:
            self.report_removed_appliances({appliance.id for appliance in appliances})
            units = {appliance.id: appliance.temperature_unit for appliance in appliances}
            for coordinator in self.coordinators.values():
                if coordinator.device_id in units:
                    coordinator.device["temperature_unit"] = units[coordinator.device_id]
            devices = {
                device_id: dict(coordinator.device)
                for device_id, coordinator in self.coordinators.items()
            }
            if devices != selected_devices(self.entry):
                if "devices" in self.entry.options:
                    self.hass.config_entries.async_update_entry(
                        self.entry, options={**self.entry.options, "devices": devices}
                    )
                else:
                    self.hass.config_entries.async_update_entry(
                        self.entry, data={**self.entry.data, "devices": devices}
                    )
        self.entry.async_create_background_task(self.hass, self.listen(), "Sub-Zero notifications")
        try:
            try:
                async with asyncio.timeout(INITIAL_STATE_TIMEOUT):
                    await asyncio.gather(*(ready.wait() for ready in self._initial_states.values()))
            except TimeoutError:
                pass
            # The appliances that pushed no snapshot are read instead, all at once, so
            # several that don't answer take no longer than one.
            unread = [
                coordinator
                for coordinator in self.coordinators.values()
                if not (coordinator.last_update_success and coordinator.data.get("appliance_model"))
            ]
            for coordinator in unread:
                if isinstance(coordinator.last_exception, InvalidAuth):
                    raise ConfigEntryAuthFailed(str(coordinator.last_exception))
            results = await asyncio.gather(
                *(coordinator.async_config_entry_first_refresh() for coordinator in unread),
                return_exceptions=True,
            )
            errors = []
            for coordinator, result in zip(unread, results, strict=True):
                if isinstance(result, ConfigEntryNotReady):
                    coordinator.data = {}
                    errors.append(result)
                elif isinstance(result, BaseException):
                    raise result
            if errors and len(errors) == len(self.coordinators):
                raise errors[0]
        finally:
            self._initial_states.clear()
        for coordinator in self.coordinators.values():
            if (
                not coordinator.last_update_success
                and coordinator.channel_error is None
                and self.client.push_connected
            ):
                self._start_recovery(coordinator)
        if self._push_error is not None and not self.client.push_connected:
            # Push failed while setting up, so status reads stand in for it.
            self._schedule_outage_reads()
        if metadata_error is not None:
            _LOGGER.warning(
                "Could not refresh appliance units; using cached units where available: %s",
                metadata_error,
            )
        for coordinator in self.fault_coordinators.values():
            self.entry.async_create_background_task(
                self.hass, coordinator.async_refresh(), "Sub-Zero faults"
            )
        if shared_connection_check_enabled(self.entry) and not self.entry.pref_disable_polling:
            self._schedule_connection_check()
            self.entry.async_on_unload(self._cancel_connection_check)

    @callback
    def report_removed_appliances(self, account: set[str]) -> None:
        """Raise a repair for each selected appliance the account no longer lists.

        Such an appliance never reports again, and nothing else says why. The repair
        goes once the appliance is back on the account or is deselected in Configure.
        """
        prefix = removed_appliance_issue(self.entry.entry_id, "")
        current = {
            removed_appliance_issue(self.entry.entry_id, device_id): coordinator
            for device_id, coordinator in self.coordinators.items()
            if device_id not in account
        }
        for domain, issue_id in list(ir.async_get(self.hass).issues):
            if domain == DOMAIN and issue_id.startswith(prefix) and issue_id not in current:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        for issue_id, coordinator in current.items():
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="appliance_removed",
                translation_placeholders={"name": coordinator.device["name"]},
            )

    @callback
    def set_error(self, error: Exception) -> None:
        for coordinator in self.coordinators.values():
            coordinator.async_push_failed(error)
        for ready in self._initial_states.values():
            ready.set()

    @callback
    def _push_failed(self, error: Exception, *, dropped: bool) -> None:
        """Report a push failure, or keep appliances available while push reconnects.

        `dropped` means a connection that delivered messages ended. A new connection
        reopens every channel, and each pushes a snapshot of current state, so a
        reconnect within PUSH_LOSS_GRACE leaves nothing to report. Until then, only
        the live reporting sensor shows the connection is down. Unless polling is
        off, status reads meanwhile keep each appliance available while they work.
        """
        self._push_error = error
        setting_up = (
            bool(self._initial_states)
            or self.entry.state is not ConfigEntryState.LOADED
            or self.hass.is_stopping
        )
        if dropped and not setting_up:
            self._push_lost_at = time.monotonic()
            _LOGGER.warning(
                "Lost Sub-Zero's notification connection, reconnecting "
                "(appliances stay available %s): %s",
                f"for up to {PUSH_LOSS_GRACE} seconds"
                if self.entry.pref_disable_polling
                else "while status reads work",
                error_summary(error),
            )
        for coordinator in self.coordinators.values():
            coordinator.async_connection_lost(error, hold=dropped and not setting_up)
        for ready in self._initial_states.values():
            ready.set()
        if not self._initial_states and not self.hass.is_stopping:
            self._schedule_outage_reads()

    @callback
    def _schedule_outage_reads(self) -> None:
        if (
            self._unsub_outage_reads is None
            and not self.entry.pref_disable_polling
            and not self._sign_in_failed
        ):
            self._unsub_outage_reads = async_call_later(
                self.hass, OUTAGE_READ_INTERVAL, self._outage_reads_job
            )

    @callback
    def _cancel_outage_reads(self) -> None:
        if self._unsub_outage_reads is not None:
            self._unsub_outage_reads()
            self._unsub_outage_reads = None

    @callback
    def _start_outage_reads(self, _now: datetime) -> None:
        """Read the status of each appliance whose state push can't confirm.

        Each read that works keeps the appliance available for another
        PUSH_LOSS_GRACE, and one that fails makes it unavailable. They repeat until
        push confirms every appliance again.
        """
        self._unsub_outage_reads = None
        if self.hass.is_stopping or self._sign_in_failed:
            return
        due = [
            coordinator
            for coordinator in self.coordinators.values()
            if coordinator.needs_outage_read
        ]
        if not due:
            return
        for coordinator in due:
            read = self._outage_reads.get(coordinator.device_id)
            if read is None or read.done():
                self._outage_reads[coordinator.device_id] = self.entry.async_create_background_task(
                    self.hass, self._outage_read(coordinator), f"{coordinator.name} - outage read"
                )
        self._schedule_outage_reads()

    async def _outage_read(self, coordinator: SubZeroCoordinator) -> None:
        try:
            await coordinator.async_outage_read()
        except HomeAssistantError:
            # The integration unloaded first.
            return
        if not coordinator.last_update_success and isinstance(
            coordinator.last_exception, ConfigEntryAuthFailed
        ):
            # Home Assistant asks for a new sign-in. Until then, reads would be refused.
            self._sign_in_failed = True
            self._cancel_outage_reads()

    @callback
    def _push_restored(self) -> None:
        """Note the first message on a connection after one dropped."""
        if self._push_lost_at is not None:
            _LOGGER.info(
                "Sub-Zero's notification connection is back after %d seconds",
                time.monotonic() - self._push_lost_at,
            )
            self._push_lost_at = None

    @callback
    def _start_recovery(self, coordinator: SubZeroCoordinator) -> None:
        recovery = self._recoveries.get(coordinator.device_id)
        if recovery is None or recovery.done():
            self._recoveries[coordinator.device_id] = self.entry.async_create_background_task(
                self.hass, coordinator.async_recover(), "Sub-Zero state recovery"
            )

    @callback
    def _read_failed(self, coordinator: SubZeroCoordinator) -> None:
        # With the channel open, no reconnect will prompt a recovery read.
        if (
            coordinator.channel_error is None
            and self.client.push_connected
            and self.entry.state is ConfigEntryState.LOADED
            and not isinstance(coordinator.last_exception, ConfigEntryAuthFailed)
        ):
            self._start_recovery(coordinator)

    async def listen(self) -> None:
        try:
            await self._listen()
        finally:
            self._cancel_outage_reads()

    async def _listen(self) -> None:
        backoff = RECONNECT_DELAY
        while True:
            started = time.monotonic()
            recoveries = self._recoveries
            canceled: set[asyncio.Task] = set()
            # Anything the connection delivers shows that it worked.
            delivered = False
            try:
                async for device_id, update in self.client.watch(list(self.coordinators)):
                    if not delivered:
                        delivered = True
                        self._push_restored()
                    coordinator = self.coordinators[device_id]
                    if isinstance(update, ApiError) or (
                        isinstance(update, StateUpdate) and update.full
                    ):
                        if recovery := recoveries.pop(device_id, None):
                            canceled.add(recovery)
                            recovery.add_done_callback(canceled.discard)
                            recovery.cancel()
                        if ready := self._initial_states.get(device_id):
                            ready.set()
                    if isinstance(update, ApiError):
                        coordinator.async_channel_failed(update)
                    elif isinstance(update, ChannelOpened):
                        coordinator.async_channel_opened()
                    else:
                        try:
                            coordinator.apply_update(update)
                        except Exception:
                            _LOGGER.exception(
                                "Skipped a Sub-Zero update for %s that could not be applied",
                                coordinator.device["name"],
                            )
                            continue
                    if (
                        not coordinator.last_update_success
                        and device_id not in self._initial_states
                        and not isinstance(coordinator.last_exception, ConfigEntryAuthFailed)
                        and (
                            isinstance(update, ChannelOpened)
                            or isinstance(update, StateUpdate)
                            and not update.properties.keys().isdisjoint(STATE_KEYS)
                        )
                    ):
                        self._start_recovery(coordinator)
                raise ApiError("Sub-Zero's notification stream ended.")
            except InvalidAuth as error:
                self._push_lost_at = None
                self._sign_in_failed = True
                self._cancel_outage_reads()
                self.set_error(error)
                self.entry.async_start_reauth(self.hass)
                return
            except ApiError as error:
                self._push_failed(error, dropped=delivered)
                retry_after = error.retry_after if isinstance(error, RateLimited) else 0
                full = isinstance(error, ConnectionLimitReached)
            except Exception as error:
                _LOGGER.exception("Sub-Zero's notification stream failed unexpectedly")
                self._push_failed(error, dropped=delivered)
                retry_after = 0
                full = False
            finally:
                pending = {*recoveries.values(), *canceled}
                for recovery in pending:
                    recovery.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                recoveries.clear()
            if full:
                # A full service admits a connection only once another client leaves,
                # so the wait, already random, doesn't grow.
                await asyncio.sleep(retry_after)
                continue
            if time.monotonic() - started >= STABLE_CONNECTION:
                backoff = RECONNECT_DELAY
                if delivered:
                    # Like the app, try again at once when a working connection drops.
                    await asyncio.sleep(retry_after + random.uniform(0, 1))
                    continue
            await asyncio.sleep(max(backoff, retry_after) + random.uniform(0, 5))
            backoff = min(backoff * 2, MAX_RECONNECT_DELAY)
