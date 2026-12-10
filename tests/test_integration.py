"""Load real HA platforms and exercise entity discovery and push lifecycle."""

import asyncio
import json
import logging
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from custom_components.subzero.api import (
    ApiError,
    Appliance,
    ChannelOpened,
    ConnectionLimitReached,
    RateLimited,
    StateUpdate,
    parse_notification,
    token_state,
)
from custom_components.subzero.auth import InvalidAuth
from custom_components.subzero.const import DOMAIN, PUSH_LOSS_GRACE
from custom_components.subzero.coordinator import (
    SubZeroAccount,
)
from tests.common import MockConfigEntry, async_fire_time_changed

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


@pytest.fixture
async def loaded(hass, tokens, request):
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Kitchen",
        unique_id="test-fridge",
        data={
            "device_id": "test-fridge",
            "temperature_unit": getattr(request, "param", "F"),
            "tokens": token_state(tokens),
        },
    )
    entry.add_to_hass(hass)
    updates = asyncio.Queue()
    connected = asyncio.Event()
    disconnected = asyncio.Event()

    async def watch(device_ids):
        assert isinstance(device_ids, list)
        client.watched.append(device_ids)
        client.push_connected = True
        connected.set()
        try:
            while True:
                event = await updates.get()
                if isinstance(event, Exception):
                    raise event
                yield event if isinstance(event, tuple) else ("test-fridge", event)
        finally:
            client.push_connected = False
            disconnected.set()

    with patch("custom_components.subzero.SubZeroClient") as factory:
        client = factory.return_value
        client.tokens = token_state(tokens)
        client.notification_stats = {
            "received": 0,
            "ignored": 0,
            "invalid": 0,
            "last_received": None,
        }
        client.last_message_at = None
        client.watched = []
        client.open_channel = AsyncMock()
        client.appliance_faults = AsyncMock(return_value=[])
        client.fault_metadata = AsyncMock(return_value=None)
        client.appliances = AsyncMock(
            return_value=[
                Appliance("test-fridge", "Kitchen", getattr(request, "param", "F")),
                Appliance("test-oven", "Wall oven", "F"),
            ]
        )
        client.state = AsyncMock(
            return_value={
                "appliance_model": "ANOTHER-MODEL",
                "ref_set_temp": 38,
                "ref_door_ajar": False,
                "ap_ssid": "private-network",
                "appliance_serial": "private-serial",
                "version": {"fw": "1.0"},
            }
        )
        client.watch = watch
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        await connected.wait()
        yield entry, client, updates, disconnected, factory
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()


async def fire_time_changed(hass, when=None):
    """Fire timers, then wait for the checks and status reads they start in the background."""
    async_fire_time_changed(hass, when)
    while checks := [
        task
        for task in hass._background_tasks
        # From Home Assistant 2026.11 the set also holds futures, which have no name.
        if isinstance(task, asyncio.Task)
        and task.get_name().endswith((" - channel check", " - outage read"))
        and not task.done()
    ]:
        await asyncio.gather(*checks, return_exceptions=True)
    await hass.async_block_till_done()


async def test_reported_properties_drive_entity_discovery(hass, loaded):
    entry, client, _, _, _ = loaded
    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert {entity.unique_id for entity in entities} == {
        "test-fridge_appliance_event",
        "test-fridge_ref_set_temp",
        "test-fridge_ref_door_ajar",
        "test-fridge_live_reporting_mode",
        "test-fridge_active_faults",
    }
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "38"
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "off"
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    assert "ap_ssid" not in coordinator.data
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, "test-fridge"), entry.entry_id
    )
    assert device.serial_number == "private-serial"
    assert coordinator.name == "subzero Kitchen"
    assert entry.runtime_data.fault_coordinators["test-fridge"].name == "subzero Kitchen faults"
    assert entry.version == 2
    assert entry.unique_id == "test-fridge"
    assert entry.data["devices"] == {"test-fridge": {"name": "Kitchen", "temperature_unit": "F"}}
    client.state.assert_awaited_once()


async def test_silent_channel_falls_back_to_a_status_read(hass, freezer, loaded):
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    client.state.return_value = {
        "appliance_model": "ANOTHER-MODEL",
        "ref_set_temp": 38,
        "ref_door_ajar": True,
    }
    await coordinator.async_check_now()
    client.open_channel.assert_awaited_once_with("test-fridge")
    assert client.state.await_count == 2
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"
    assert coordinator.push_stats["channel_reopens"] == 1
    assert coordinator.push_stats["silent_channels"] == 1
    assert coordinator.push_stats["check_reads"] == 1
    assert coordinator.push_stats["missed_updates"] == 1
    assert coordinator.push_stats["connection_renewals"] == 1
    # Each is recorded at the time of the check, to compare across appliances.
    now = dt_util.utcnow().isoformat()
    assert list(coordinator.silent_channel_times) == [now]
    assert list(coordinator.connection_renewal_times) == [now]
    client.renew_connection.assert_called_once_with()
    await updates.put(StateUpdate({"ref_door_ajar": False}, full=False))
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "off"


async def test_status_check_reads_the_snapshot_a_reopened_channel_pushes(
    hass, freezer, loaded, monkeypatch
):
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    monkeypatch.setattr("custom_components.subzero.coordinator.SNAPSHOT_TIMEOUT", 16)

    async def reopen(device_id):
        await updates.put(
            StateUpdate(
                {"appliance_model": "ANOTHER-MODEL", "ref_set_temp": 39, "ref_door_ajar": True},
                full=True,
            )
        )

    client.open_channel.side_effect = reopen
    await coordinator.async_check_now()
    client.open_channel.assert_awaited_once_with("test-fridge")
    client.state.assert_awaited_once()
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "39"
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"
    assert coordinator.push_stats["check_reads"] == 1
    assert coordinator.push_stats["missed_updates"] == 1
    assert coordinator.push_stats["silent_channels"] == 0
    assert coordinator.unpushed_changes == {"ref_door_ajar": 1, "ref_set_temp": 1}
    client.renew_connection.assert_not_called()
    # The snapshot schedules the next check, three minutes later while the door it
    # reported stays open.
    freezer.tick(timedelta(minutes=2, seconds=58))
    await fire_time_changed(hass)
    assert client.open_channel.await_count == 1
    freezer.tick(timedelta(seconds=3))
    await fire_time_changed(hass)
    assert client.open_channel.await_count == 2
    assert coordinator.push_stats["watch_checks"] == 1
    client.state.assert_awaited_once()


async def test_change_pushed_before_the_snapshot_is_not_missed(hass, loaded, monkeypatch):
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    monkeypatch.setattr("custom_components.subzero.coordinator.SNAPSHOT_TIMEOUT", 16)

    async def reopen(device_id):
        await updates.put(StateUpdate({"ref_door_ajar": True}, full=False))
        await updates.put(
            StateUpdate({**client.state.return_value, "ref_door_ajar": True}, full=True)
        )

    client.open_channel.side_effect = reopen
    await coordinator.async_check_now()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"
    assert coordinator.push_stats["missed_updates"] == 0
    assert coordinator.unpushed_changes == {}


async def test_silent_channel_renews_push_once_per_silent_spell(hass, loaded, monkeypatch):
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    await coordinator.async_check_now()
    await coordinator.async_check_now()
    assert client.state.await_count == 3
    assert coordinator.push_stats["silent_channels"] == 2
    assert coordinator.push_stats["connection_renewals"] == 1
    client.renew_connection.assert_called_once_with()

    async def reopen(device_id):
        await updates.put(StateUpdate(dict(client.state.return_value), full=True))

    client.open_channel.side_effect = reopen
    monkeypatch.setattr("custom_components.subzero.coordinator.SNAPSHOT_TIMEOUT", 16)
    await coordinator.async_check_now()
    assert client.state.await_count == 3
    client.open_channel.side_effect = None
    monkeypatch.setattr("custom_components.subzero.coordinator.SNAPSHOT_TIMEOUT", 0)
    await coordinator.async_check_now()
    assert coordinator.push_stats["silent_channels"] == 3
    assert coordinator.push_stats["connection_renewals"] == 2
    assert client.renew_connection.call_count == 2
    assert len(coordinator.silent_channel_times) == 3
    assert len(coordinator.connection_renewal_times) == 2


async def test_push_during_a_silent_check_leaves_one_next_check(hass, loaded):
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    # An open door keeps the checks coming.
    client.state.return_value = {**client.state.return_value, "ref_door_ajar": True}
    await updates.put(StateUpdate({"ref_door_ajar": True}, full=False))
    await hass.async_block_till_done()

    async def reopen(device_id):
        # The channel still delivers a change, which schedules a check, but no snapshot.
        await updates.put(StateUpdate({"ref_set_temp": 37}, full=False))
        for _ in range(100):
            if coordinator.data["ref_set_temp"] == 37:
                return
            await asyncio.sleep(0)
        raise AssertionError("The pushed change arrived after the reopen")

    client.open_channel.side_effect = reopen
    start = dt_util.utcnow()
    await fire_time_changed(hass, start + timedelta(minutes=3, seconds=2))
    assert coordinator.push_stats["silent_channels"] == 1
    client.open_channel.side_effect = None
    await fire_time_changed(hass, start + timedelta(minutes=6, seconds=4))
    assert client.open_channel.await_count == 2
    assert client.state.await_count == 3


async def test_status_refresh_counts_only_changes_push_should_have_reported(hass, loaded):
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    read = dict(client.state.return_value)
    await updates.put(
        StateUpdate(
            {
                "time": "2026-10-08T02:00:00-04:00",
                "uptime": "387:52:1",
                "ap_rssi": -50,
                "ref_set_temp": 37,
                "version": {"fw": "1.0"},
            },
            full=False,
        )
    )
    await hass.async_block_till_done()
    client.state.return_value = {
        **read,
        "time": "2026-10-08T06:10:00+00:00",
        "uptime": "388:02:3",
        "ap_rssi": -52,
        "ref_set_temp": 38,
        "version": {"fw": "1.1"},
    }
    await coordinator.async_check_now()
    await coordinator.async_check_now()
    assert coordinator.push_stats["check_reads"] == 2
    assert coordinator.unpushed_changes == {"ref_set_temp": 1, "version": 1}
    assert coordinator.push_stats["missed_updates"] == 0


async def test_door_change_pushed_during_a_status_refresh_is_not_missed(hass, loaded):
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    stale = dict(client.state.return_value)

    async def read(device_id):
        await updates.put(StateUpdate({"ref_door_ajar": True}, full=False))
        for _ in range(100):
            if coordinator.data.get("ref_door_ajar"):
                return stale
            await asyncio.sleep(0)
        raise AssertionError("The pushed door change arrived after the read")

    client.state.side_effect = read
    await coordinator.async_check_now()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"
    assert coordinator.push_stats["silent_channels"] == 1
    assert coordinator.push_stats["missed_updates"] == 0
    assert coordinator.unpushed_changes == {}


async def test_snapshot_after_the_wait_does_not_renew_push(hass, loaded):
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    current = dict(client.state.return_value)
    snapshots = coordinator.push_stats["snapshots"]

    async def read(device_id):
        # The reopened channel answers just after the wait, during the status read.
        await updates.put(StateUpdate(dict(current), full=True))
        for _ in range(100):
            if coordinator.push_stats["snapshots"] > snapshots:
                return current
            await asyncio.sleep(0)
        raise AssertionError("The snapshot arrived after the read")

    client.state.side_effect = read
    await coordinator.async_check_now()
    assert coordinator.push_stats["silent_channels"] == 1
    assert coordinator.push_stats["connection_renewals"] == 0
    client.renew_connection.assert_not_called()


async def test_pushed_change_lets_a_later_silent_spell_renew_push(hass, loaded):
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    await coordinator.async_check_now()
    client.renew_connection.assert_called_once_with()
    # The appliance pushes again, then goes quiet.
    await updates.put(StateUpdate({"ref_set_temp": 37}, full=False))
    await hass.async_block_till_done()
    await coordinator.async_check_now()
    assert client.renew_connection.call_count == 2


@pytest.mark.logs_errors
async def test_unexpected_check_error_keeps_watching(hass, loaded):
    _, client, updates, _, _ = loaded
    client.state.return_value = {**client.state.return_value, "ref_door_ajar": True}
    await updates.put(StateUpdate({"ref_door_ajar": True}, full=False))
    await hass.async_block_till_done()
    start = dt_util.utcnow()
    client.open_channel.side_effect = RuntimeError("Unexpected")
    await fire_time_changed(hass, start + timedelta(minutes=3, seconds=2))
    client.open_channel.side_effect = None
    await fire_time_changed(hass, start + timedelta(minutes=6, seconds=4))
    assert client.open_channel.await_count == 2


async def test_check_due_during_a_running_check_waits_for_the_next(hass, loaded):
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    await updates.put(StateUpdate({"ref_door_ajar": True}, full=False))
    await hass.async_block_till_done()
    running = hass.loop.create_future()
    coordinator._check_task = running
    coordinator._start_check(dt_util.utcnow())
    await hass.async_block_till_done()
    client.open_channel.assert_not_awaited()
    assert coordinator._unsub_check is not None
    running.cancel()


async def test_failed_channel_reopen_keeps_the_appliance_available(hass, loaded):
    entry, client, _, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    client.state.return_value = {**client.state.return_value, "ref_door_ajar": True}
    client.open_channel.side_effect = ApiError("Offline")
    await coordinator.async_check_now()
    assert client.state.await_count == 2
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"
    assert coordinator.last_update_success
    assert coordinator.push_stats["channel_reopens"] == 1
    assert coordinator.push_stats["silent_channels"] == 0
    client.renew_connection.assert_not_called()


async def test_push_only_makes_no_checks_without_an_event(hass, loaded):
    _, client, updates, _, _ = loaded
    await updates.put(StateUpdate({"ref_set_temp": 37}, full=False))
    await fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=2))
    client.open_channel.assert_not_awaited()
    client.state.assert_awaited_once()


async def test_push_change_postpones_a_watch_check(hass, freezer, loaded):
    _, client, updates, _, _ = loaded
    await updates.put(StateUpdate({"ref_door_ajar": True}, full=False))
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=1))
    await updates.put(StateUpdate({"ref_set_temp": 37}, full=False))
    await hass.async_block_till_done()
    # Past when the door alone would have been checked.
    freezer.tick(timedelta(minutes=2, seconds=2))
    await fire_time_changed(hass)
    client.open_channel.assert_not_awaited()
    freezer.tick(timedelta(minutes=1))
    await fire_time_changed(hass)
    client.open_channel.assert_awaited_once_with("test-fridge")


@pytest.mark.parametrize("interval", [0, 60, 600])
async def test_upgrade_drops_the_status_refresh_interval(hass, loaded, interval):
    entry, _, _, _, _ = loaded
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.config_entries.async_update_entry(
        entry, options={"status_poll_interval": interval}, minor_version=4
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.minor_version == 6
    assert entry.options == {}
    assert entry.pref_disable_polling is False


async def test_disabled_polling_stops_channel_checks(hass, loaded):
    entry, client, updates, _, _ = loaded
    hass.config_entries.async_update_entry(entry, pref_disable_polling=True)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    reads = client.state.await_count
    await updates.put(StateUpdate({"ref_door_ajar": True}, full=False))
    await fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=2))
    client.open_channel.assert_not_awaited()
    assert client.state.await_count == reads


async def enable_shared_connection_check(hass, entry):
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "shared_connection_check": True}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    return entry.runtime_data.coordinators["test-fridge"]


async def test_shared_connection_check_runs_while_the_connection_is_quiet(hass, freezer, loaded):
    entry, client, _, _, _ = loaded
    coordinator = await enable_shared_connection_check(hass, entry)
    freezer.tick(timedelta(minutes=2, seconds=58))
    await fire_time_changed(hass)
    client.open_channel.assert_not_awaited()
    freezer.tick(timedelta(seconds=3))
    await fire_time_changed(hass)
    client.open_channel.assert_awaited_once_with("test-fridge")
    assert coordinator.push_stats["connection_checks"] == 1
    # A message shows the connection delivers, so the next check waits from it.
    freezer.tick(timedelta(minutes=2))
    client.last_message_at = time.monotonic()
    freezer.tick(timedelta(seconds=61))
    await fire_time_changed(hass)
    assert client.open_channel.await_count == 1
    freezer.tick(timedelta(minutes=2))
    await fire_time_changed(hass)
    assert client.open_channel.await_count == 2


async def test_upgrade_drops_the_check_intervals(hass, loaded):
    entry, _, _, _, _ = loaded
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    options = {
        **entry.options,
        "follow_up_checks": False,
        "shared_connection_check": True,
    }
    hass.config_entries.async_update_entry(
        entry,
        options={
            **options,
            "follow_up_check_interval": 5,
            "shared_connection_check_interval": 15,
        },
        minor_version=5,
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.minor_version == 6
    # The checks stay on or off as they were; only the intervals, now fixed, go.
    assert entry.options == options


async def test_disabled_polling_stops_the_shared_connection_check(hass, loaded):
    entry, client, _, _, _ = loaded
    hass.config_entries.async_update_entry(entry, pref_disable_polling=True)
    await enable_shared_connection_check(hass, entry)
    await fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=2))
    client.open_channel.assert_not_awaited()


async def test_rate_limited_status_refresh_keeps_push_state(hass, loaded):
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    client.state.side_effect = RateLimited(600)
    await coordinator.async_check_now()
    assert client.state.await_count == 2
    assert coordinator.last_update_success
    assert coordinator.push_stats["skipped_reads"] == 1
    assert coordinator.push_stats["check_reads"] == 0
    assert coordinator.push_stats["silent_channels"] == 1
    # A new connection would fail on the same rate limit.
    client.renew_connection.assert_not_called()
    await updates.put(StateUpdate({"ref_door_ajar": True}, full=False))
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"
    assert client.state.await_count == 2


async def test_failed_check_read_recovers_the_appliance(hass, freezer, loaded, monkeypatch):
    entry, client, _, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    monkeypatch.setattr("custom_components.subzero.coordinator.random.uniform", lambda *_: 0)
    state = client.state.return_value
    client.state.side_effect = [ApiError("Offline"), ApiError("Offline"), state, state]
    await coordinator.async_check_now()
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "unavailable"
    assert client.state.await_count == 3
    freezer.tick(timedelta(seconds=31))
    await fire_time_changed(hass)
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "off"
    assert client.state.await_count == 4
    # Recovered, push alone keeps state again.
    freezer.tick(timedelta(hours=1))
    await fire_time_changed(hass)
    assert client.state.await_count == 4


async def test_recovery_after_rate_limit_schedules_no_check(hass, loaded):
    entry, client, _, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    state = client.state.return_value
    client.state.side_effect = [RateLimited(5), state, state]
    now = dt_util.utcnow()
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.last_update_success
    assert client.state.await_count == 3
    await fire_time_changed(hass, now + timedelta(seconds=7))
    assert client.state.await_count == 3
    await fire_time_changed(hass, now + timedelta(hours=1))
    assert client.state.await_count == 3
    client.open_channel.assert_not_awaited()


def answer_reopens(client, updates, monkeypatch):
    """Push a snapshot for each reopen, like an appliance whose channel works."""
    monkeypatch.setattr("custom_components.subzero.coordinator.SNAPSHOT_TIMEOUT", 16)

    async def reopen(device_id):
        await updates.put(StateUpdate(dict(client.state.return_value), full=True))

    client.open_channel.side_effect = reopen


async def test_alert_starts_a_check_then_watches_for_ten_minutes(
    hass, freezer, loaded, monkeypatch
):
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    answer_reopens(client, updates, monkeypatch)
    coordinator.async_receive_event(dt_util.utcnow() + timedelta(seconds=1), 7, 101)
    freezer.tick(timedelta(seconds=3))
    await fire_time_changed(hass)
    client.open_channel.assert_awaited_once_with("test-fridge")
    assert coordinator.push_stats["alert_checks"] == 1
    # Its snapshot schedules the next check three minutes later.
    freezer.tick(timedelta(minutes=2, seconds=58))
    await fire_time_changed(hass)
    assert client.open_channel.await_count == 1
    freezer.tick(timedelta(seconds=3))
    await fire_time_changed(hass)
    assert client.open_channel.await_count == 2
    assert coordinator.push_stats["watch_checks"] == 1
    # Ten minutes after the alert, push alone keeps state again.
    freezer.tick(timedelta(minutes=9))
    await fire_time_changed(hass)
    assert client.open_channel.await_count == 3
    freezer.tick(timedelta(hours=1))
    await fire_time_changed(hass)
    assert client.open_channel.await_count == 3
    assert coordinator.push_stats["watch_checks"] == 2
    client.state.assert_awaited_once()


async def test_open_door_is_watched_until_it_reads_closed(hass, freezer, loaded):
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    await updates.put(StateUpdate({"ref_door_ajar": True}, full=False))
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=2, seconds=58))
    await fire_time_changed(hass)
    client.open_channel.assert_not_awaited()
    freezer.tick(timedelta(seconds=3))
    await fire_time_changed(hass)
    # The channel stays silent, and the status read finds the door closed.
    client.open_channel.assert_awaited_once_with("test-fridge")
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "off"
    assert coordinator.push_stats["watch_checks"] == 1
    assert coordinator.push_stats["missed_updates"] == 1
    freezer.tick(timedelta(hours=1))
    await fire_time_changed(hass)
    assert client.open_channel.await_count == 1


async def test_door_left_open_is_watched_for_fifteen_minutes(hass, freezer, loaded):
    entry, client, updates, _, _ = loaded
    client.state.return_value = {**client.state.return_value, "ref_door_ajar": True}
    await updates.put(StateUpdate({"ref_door_ajar": True}, full=False))
    await hass.async_block_till_done()
    for _ in range(5):
        freezer.tick(timedelta(minutes=3, seconds=2))
        await fire_time_changed(hass)
    assert client.open_channel.await_count == 5
    # Open longer than 15 minutes, the door is probably open on purpose.
    freezer.tick(timedelta(hours=1))
    await fire_time_changed(hass)
    assert client.open_channel.await_count == 5


async def test_status_read_does_not_postpone_a_check(hass, freezer, loaded):
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    client.state.return_value = {**client.state.return_value, "ref_door_ajar": True}
    await updates.put(StateUpdate({"ref_door_ajar": True}, full=False))
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=1))
    # A read, such as one confirming a control, shows nothing about push.
    await coordinator.async_refresh()
    freezer.tick(timedelta(minutes=2, seconds=2))
    await fire_time_changed(hass)
    client.open_channel.assert_awaited_once_with("test-fridge")


async def test_disabled_polling_still_checks_after_an_alert(hass, loaded):
    entry, client, _, _, _ = loaded
    hass.config_entries.async_update_entry(entry, pref_disable_polling=True)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    start = dt_util.utcnow()
    coordinator.async_receive_event(start + timedelta(seconds=1), 7, 101)
    await fire_time_changed(hass, start + timedelta(seconds=3))
    client.open_channel.assert_awaited_once_with("test-fridge")
    # No shorter checks follow it.
    await fire_time_changed(hass, start + timedelta(hours=2))
    client.open_channel.assert_awaited_once()


async def reload_with_options(hass, entry, **options):
    hass.config_entries.async_update_entry(entry, options={**entry.options, **options})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    return entry.runtime_data.coordinators["test-fridge"]


async def test_follow_up_checks_off_leave_only_the_alert_check(hass, freezer, loaded, monkeypatch):
    entry, client, updates, _, _ = loaded
    coordinator = await reload_with_options(hass, entry, follow_up_checks=False)
    answer_reopens(client, updates, monkeypatch)
    coordinator.async_receive_event(dt_util.utcnow() + timedelta(seconds=1), 7, 101)
    freezer.tick(timedelta(seconds=3))
    await fire_time_changed(hass)
    client.open_channel.assert_awaited_once_with("test-fridge")
    # Neither the event nor a door left open adds follow-up checks.
    await updates.put(StateUpdate({"ref_door_ajar": True}, full=False))
    await hass.async_block_till_done()
    for _ in range(8):
        freezer.tick(timedelta(minutes=2, seconds=1))
        await fire_time_changed(hass)
    client.open_channel.assert_awaited_once()
    assert coordinator.push_stats["alert_checks"] == 1
    assert coordinator.push_stats["watch_checks"] == 0


async def test_alerts_start_at_most_one_check_a_minute(hass, freezer, loaded):
    entry, _, _, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    coordinator.async_receive_event(dt_util.utcnow() + timedelta(seconds=1), 7, 101)
    freezer.tick(timedelta(seconds=3))
    await fire_time_changed(hass)
    assert coordinator.push_stats["alert_checks"] == 1
    freezer.tick(timedelta(seconds=27))
    coordinator.async_receive_event(dt_util.utcnow(), 8, 102)
    freezer.tick(timedelta(seconds=28))
    await fire_time_changed(hass)
    assert coordinator.push_stats["alert_checks"] == 1
    freezer.tick(timedelta(seconds=6))
    await fire_time_changed(hass)
    assert coordinator.push_stats["alert_checks"] == 2


async def test_check_started_after_an_alert_covers_it(hass, freezer, loaded):
    entry, client, _, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    coordinator.async_receive_event(dt_util.utcnow() + timedelta(seconds=1), 7, 101)
    await coordinator.async_check_now()
    freezer.tick(timedelta(seconds=3))
    await fire_time_changed(hass)
    client.open_channel.assert_awaited_once_with("test-fridge")
    assert coordinator.push_stats["manual_checks"] == 1
    assert coordinator.push_stats["alert_checks"] == 0


async def test_event_found_by_a_status_read_starts_no_check(hass, freezer, loaded):
    entry, client, _, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    received = []
    coordinator.async_add_event_listener(received.append)
    read = client.state.return_value
    client.state.return_value = {**read, "notifs": []}
    # The first history only sets the baseline.
    await coordinator.async_refresh()
    when = (dt_util.utcnow() + timedelta(seconds=1)).isoformat()
    client.state.return_value = {
        **read,
        "notifs": [{"notif_seq": 7, "notif_type": 101, "timestamp": when}],
    }
    await coordinator.async_refresh()
    assert len(received) == 1
    freezer.tick(timedelta(seconds=3))
    await fire_time_changed(hass)
    client.open_channel.assert_not_awaited()


async def test_refresh_action_checks_the_selected_appliance(hass, loaded):
    entry, client, _, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, "test-fridge"), entry.entry_id
    )
    client.state.return_value = {**client.state.return_value, "ref_door_ajar": True}
    await hass.services.async_call(DOMAIN, "refresh", {"device_id": device.id}, blocking=True)
    client.open_channel.assert_awaited_once_with("test-fridge")
    assert coordinator.push_stats["manual_checks"] == 1
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "refresh", {"device_id": ["not-a-device"]}, blocking=True
        )


async def test_refresh_action_joins_a_running_check(hass, loaded):
    entry, client, _, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, "test-fridge"), entry.entry_id
    )
    reopened = asyncio.Event()
    release = asyncio.Event()

    async def reopen(device_id):
        reopened.set()
        await release.wait()

    client.open_channel.side_effect = reopen
    running = hass.async_create_task(coordinator.async_check_now())
    await reopened.wait()
    action = hass.async_create_task(
        hass.services.async_call(DOMAIN, "refresh", {"device_id": device.id}, blocking=True)
    )
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(running, action)
    client.open_channel.assert_awaited_once()
    assert coordinator.push_stats["manual_checks"] == 1


async def test_alert_during_a_check_is_checked_after_it(hass, freezer, loaded):
    """The running check reopened the channel before the alert, so it doesn't cover it."""
    entry, client, _, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    reopened = asyncio.Event()
    release = asyncio.Event()

    async def reopen(device_id):
        reopened.set()
        await release.wait()

    client.open_channel.side_effect = reopen
    running = hass.async_create_task(coordinator.async_check_now())
    await reopened.wait()
    freezer.tick(timedelta(seconds=1))
    coordinator.async_receive_event(dt_util.utcnow(), 7, 101)
    freezer.tick(timedelta(seconds=3))
    async_fire_time_changed(hass)
    await asyncio.sleep(0)
    # Only the running check has reopened the channel.
    client.open_channel.assert_awaited_once()
    assert coordinator.push_stats["alert_checks"] == 0
    client.open_channel.side_effect = None
    release.set()
    await running
    freezer.tick(timedelta(seconds=3))
    await fire_time_changed(hass)
    assert client.open_channel.await_count == 2
    assert coordinator.push_stats["manual_checks"] == 1
    assert coordinator.push_stats["alert_checks"] == 1


async def test_refresh_cut_short_by_unloading_is_an_error(hass, loaded):
    """Saving Configure reloads the entry, which cancels a check under way."""
    entry, client, _, _, _ = loaded
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, "test-fridge"), entry.entry_id
    )
    reopened = asyncio.Event()

    async def reopen(device_id):
        reopened.set()
        await asyncio.Event().wait()

    client.open_channel.side_effect = reopen
    action = hass.async_create_task(
        hass.services.async_call(DOMAIN, "refresh", {"device_id": device.id}, blocking=True)
    )
    await reopened.wait()
    await hass.config_entries.async_unload(entry.entry_id)
    await asyncio.wait([action])
    assert not action.cancelled()
    with pytest.raises(HomeAssistantError, match="unloaded"):
        action.result()


async def test_status_read_cut_short_by_unloading_is_an_error(hass, loaded):
    entry, client, _, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    reading = asyncio.Event()

    async def state(device_id):
        reading.set()
        await asyncio.Event().wait()

    client.state.side_effect = state
    read = hass.async_create_task(coordinator.async_refresh())
    await reading.wait()
    await hass.config_entries.async_unload(entry.entry_id)
    await asyncio.wait([read])
    assert not read.cancelled()
    with pytest.raises(HomeAssistantError, match="unloaded"):
        read.result()


async def test_an_out_of_range_appliance_clock_keeps_push_going(hass, loaded, caplog):
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    for properties in ({"time": "0001-01-01T00:00:00+05:00"}, {"ref_set_temp": 40}):
        await updates.put(StateUpdate(properties, full=False))
        await hass.async_block_till_done()
    assert coordinator.data["ref_set_temp"] == 40
    assert coordinator.clock_zone is None
    assert "failed unexpectedly" not in caplog.text
    assert len(client.watched) == 1


@pytest.mark.logs_errors
async def test_an_update_that_cannot_be_applied_is_skipped(hass, loaded, caplog, monkeypatch):
    """One bad update used to end push for every appliance, again on each reconnect."""
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    apply_update = coordinator.apply_update

    def apply(update):
        if update.properties.get("ref_set_temp") == 99:
            raise RuntimeError("unexpected")
        apply_update(update)

    monkeypatch.setattr(coordinator, "apply_update", apply)
    for temperature in (99, 40):
        await updates.put(StateUpdate({"ref_set_temp": temperature}, full=False))
        await hass.async_block_till_done()
    assert coordinator.data["ref_set_temp"] == 40
    assert "Skipped a Sub-Zero update for Kitchen that could not be applied" in caplog.text
    assert "failed unexpectedly" not in caplog.text
    assert len(client.watched) == 1


async def test_snapshot_after_a_silent_check_records_how_late_it_was(hass, loaded):
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    client.connections = 1
    await coordinator.async_check_now()
    record = coordinator.recent_checks[-1]
    assert record["result"] == "silent"
    await updates.put(StateUpdate(dict(client.state.return_value), full=True))
    await hass.async_block_till_done()
    assert record["late_snapshot_seconds"] >= 0
    # A snapshot on a renewed connection answers that connection's own reopen.
    await coordinator.async_check_now()
    client.connections = 2
    await updates.put(StateUpdate(dict(client.state.return_value), full=True))
    await hass.async_block_till_done()
    assert coordinator.recent_checks[-1]["result"] == "silent"
    assert "late_snapshot_seconds" not in coordinator.recent_checks[-1]


async def test_initial_push_can_load_without_a_status_read(hass, loaded, monkeypatch):
    entry, client, _, _, _ = loaded
    monkeypatch.setattr("custom_components.subzero.coordinator.INITIAL_STATE_TIMEOUT", 16)
    closed = asyncio.Event()

    async def watch(device_ids):
        try:
            yield (
                "test-fridge",
                StateUpdate({"appliance_model": "ANOTHER-MODEL", "ref_door_ajar": True}, full=True),
            )
            await asyncio.Event().wait()
        finally:
            closed.set()

    client.watch = watch
    client.state.reset_mock()
    client.state.side_effect = ApiError("Status reads unavailable")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"
    client.state.assert_not_awaited()
    await hass.config_entries.async_unload(entry.entry_id)
    assert closed.is_set()


async def test_startup_read_keeps_newer_push_state(hass, loaded):
    entry, client, _, _, _ = loaded
    connected = asyncio.Event()
    delivered = asyncio.Event()
    updates = asyncio.Queue()

    async def watch(device_ids):
        connected.set()
        while True:
            yield "test-fridge", await updates.get()
            delivered.set()

    async def state(device_id):
        assert connected.is_set()
        await updates.put(StateUpdate({"ref_door_ajar": True}, full=False))
        await delivered.wait()
        return {"appliance_model": "ANOTHER-MODEL", "ref_door_ajar": False, "ref_set_temp": 38}

    client.watch = watch
    client.state.side_effect = state
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "38"


async def test_serial_follows_newer_push_state(hass, loaded):
    entry, client, _, _, _ = loaded
    connected = asyncio.Event()
    delivered = asyncio.Event()
    updates = asyncio.Queue()

    async def watch(device_ids):
        connected.set()
        while True:
            yield "test-fridge", await updates.get()
            delivered.set()

    async def state(device_id):
        assert connected.is_set()
        await updates.put(
            StateUpdate(
                {"appliance_model": "PUSHED-MODEL", "appliance_serial": "pushed-serial"},
                full=True,
            )
        )
        await delivered.wait()
        return {"appliance_model": "ANOTHER-MODEL", "appliance_serial": "read-serial"}

    client.watch = watch
    client.state.side_effect = state
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    registry = dr.async_get(hass)
    device = registry.async_get_device_by_identifier((DOMAIN, "test-fridge"), entry.entry_id)
    assert (device.model, device.serial_number) == ("PUSHED-MODEL", "pushed-serial")
    await updates.put(StateUpdate({"appliance_serial": "later-serial"}, full=False))
    await hass.async_block_till_done()
    assert registry.async_get(device.id).serial_number == "later-serial"
    await updates.put(StateUpdate({"appliance_model": "REPLACED-MODEL"}, full=True))
    await hass.async_block_till_done()
    assert registry.async_get(device.id).serial_number is None


async def test_startup_push_survives_a_pending_status_read_failure(hass, loaded):
    entry, client, _, _, _ = loaded
    updates = asyncio.Queue()
    delivered = asyncio.Event()

    async def watch(device_ids):
        while True:
            yield "test-fridge", await updates.get()
            delivered.set()

    async def state(device_id):
        await updates.put(
            StateUpdate(
                {"appliance_model": "ANOTHER-MODEL", "ref_door_ajar": True, "ref_set_temp": 38},
                full=True,
            )
        )
        await delivered.wait()
        raise ApiError("Status request timed out")

    client.watch = watch
    client.state.side_effect = state
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "38"


async def test_startup_status_does_not_hide_a_rejected_channel(hass, loaded):
    entry, client, _, _, _ = loaded
    updates = asyncio.Queue()
    delivered = asyncio.Event()
    closed = asyncio.Event()

    async def watch(device_ids):
        try:
            while True:
                yield "test-fridge", await updates.get()
                delivered.set()
        finally:
            closed.set()

    async def state(device_id):
        await updates.put(ApiError("Channel rejected"))
        await delivered.wait()
        return {"appliance_model": "ANOTHER-MODEL", "ref_door_ajar": False}

    client.watch = watch
    client.state.side_effect = state
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "unavailable"
    assert closed.is_set()


async def test_startup_stream_auth_failure_stops_before_status_reads(hass, loaded):
    entry, client, _, _, _ = loaded

    async def watch(device_ids):
        raise InvalidAuth("Sign in again")
        yield

    client.watch = watch
    client.state.reset_mock()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    client.state.assert_not_awaited()
    assert len(hass.config_entries.flow.async_progress_by_handler(DOMAIN)) == 1


async def test_partial_push_merges_new_properties(hass, loaded):
    entry, client, updates, _, _ = loaded
    await updates.put(StateUpdate({"ref_door_ajar": True, "frz_set_temp": 0}, full=False))
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "38"
    assert hass.states.get("sensor.kitchen_freezer_setpoint").state == "0"
    await updates.put(StateUpdate({"ref_door_ajar": False}, full=False))
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "off"
    client.state.assert_awaited_once()


async def test_debug_log_reports_push_updates_without_network_identifiers(hass, loaded, caplog):
    _, _, updates, _, _ = loaded
    caplog.set_level(logging.DEBUG, logger="custom_components.subzero.coordinator")
    await updates.put(
        StateUpdate(
            {
                "ref_door_ajar": True,
                "ipv4_addr": "192.0.2.1",
                "device_wlan_id": "001122334455",
                "ap_ssid": "private-network",
                "version": {"fw": "2.27", "nested": [[[]]]},
            },
            full=False,
        )
    )
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"
    assert "Kitchen update: {'ref_door_ajar': True}" in caplog.text
    for private in ("192.0.2.1", "001122334455", "private-network"):
        assert private not in caplog.text


@pytest.mark.parametrize(
    "pload",
    [
        {"ref_door_ajar": True},
        {"resp": {"ref_door_ajar": True}},
        {"appliance_model": "ANOTHER-MODEL", "ref_door_ajar": True},
        {"resp": {"appliance_model": "ANOTHER-MODEL", "ref_door_ajar": True}},
        {"appliance_model": "SIBLING-MODEL", "props": {"ref_door_ajar": True}},
    ],
)
async def test_cloud_payload_shapes_update_doors_without_losing_other_state(hass, loaded, pload):
    _, _, updates, _, _ = loaded
    envelope = {
        "DeviceId": "test-fridge",
        "Payload": {"api.async_channel": {"type": 2, "pload": pload}},
    }
    event = {"type": 1, "target": "ConnectedApplianceMessage", "arguments": [json.dumps(envelope)]}
    parsed = parse_notification(event, "test-owner", ["test-fridge"])
    await updates.put(parsed)
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "38"


async def test_status_read_drops_missing_properties(hass, loaded):
    entry, client, _, _, _ = loaded
    client.state.return_value = {"appliance_model": "ANOTHER-MODEL", "ref_door_ajar": False}
    await entry.runtime_data.coordinators["test-fridge"].async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "unavailable"
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "off"


async def test_token_rotation_is_saved_without_password(hass, loaded):
    entry, _, _, _, factory = loaded
    save_tokens = factory.call_args.args[3]
    renewed = {**entry.data["tokens"], "refresh_token": "renewed"}
    await save_tokens(renewed)
    assert entry.data["tokens"] == renewed
    assert "password" not in entry.data


@pytest.mark.parametrize("push", [False, True])
async def test_firmware_updates_device_registry_without_reload(hass, loaded, push):
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    registry = dr.async_get(hass)
    device = registry.async_get_device_by_identifier((DOMAIN, "test-fridge"), entry.entry_id)
    assert device.sw_version == "1.0"
    if push:
        await updates.put(StateUpdate({"version": {"fw": "2.0"}}, full=False))
    else:
        client.state.return_value["version"] = {"fw": "2.0"}
        await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert registry.async_get(device.id).sw_version == "2.0"
    assert coordinator.device_fields["sw_version"] == "2.0"
    await hass.config_entries.async_unload(entry.entry_id)
    coordinator.apply_update(StateUpdate({"version": {"fw": "3.0"}}, full=False))
    assert registry.async_get(device.id).sw_version == "2.0"


async def test_unload_closes_push_listener(hass, loaded):
    entry, _, _, disconnected, _ = loaded
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert disconnected.is_set()


@pytest.mark.parametrize("loaded", ["K", None], indirect=True)
async def test_unknown_units_skip_temperature_entities(hass, loaded):
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "off"
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint") is None


@pytest.mark.parametrize("options", [False, True])
async def test_reload_refreshes_saved_units(hass, loaded, options):
    entry, client, _, _, _ = loaded
    selected = {"test-fridge": {"name": "Kitchen", "temperature_unit": "F"}}
    if options:
        hass.config_entries.async_update_entry(entry, options={"devices": selected})
    tokens = entry.data["tokens"]
    client.appliances.return_value = [
        Appliance("test-fridge", "Renamed in app", "C"),
        Appliance("test-oven", "Unselected oven", "F"),
    ]
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert client.appliances.await_count == 2
    source = entry.options if options else entry.data
    assert source["devices"] == {"test-fridge": {"name": "Kitchen", "temperature_unit": "C"}}
    assert entry.data["tokens"] == tokens
    if options:
        assert entry.data["devices"] == selected
    assert set(entry.runtime_data.coordinators) == {"test-fridge"}
    assert entry.runtime_data.coordinators["test-fridge"].device == {
        "name": "Kitchen",
        "temperature_unit": "C",
    }
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "38"
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "off"

    client.appliances.side_effect = ApiError("Temporarily unavailable")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert client.appliances.await_count == 3
    assert entry.runtime_data.coordinators["test-fridge"].device["temperature_unit"] == "C"
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "38"
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "off"

    client.appliances.side_effect = None
    client.appliances.return_value = [Appliance("test-fridge", "Kitchen", "F")]
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert client.appliances.await_count == 4
    source = entry.options if options else entry.data
    assert source["devices"] == selected
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "38"


@pytest.mark.parametrize("options", [False, True])
async def test_missing_metadata_preserves_saved_units(hass, loaded, options):
    entry, client, _, _, _ = loaded
    selected = {
        **entry.data["devices"],
        "test-oven": {"name": "Wall oven", "temperature_unit": "F"},
    }
    if options:
        hass.config_entries.async_update_entry(entry, options={"devices": selected})
    else:
        hass.config_entries.async_update_entry(entry, data={**entry.data, "devices": selected})
    client.appliances.return_value = [Appliance("test-oven", "Wall oven", "C")]
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    source = entry.options if options else entry.data
    assert source["devices"] == {
        "test-fridge": {"name": "Kitchen", "temperature_unit": "F"},
        "test-oven": {"name": "Wall oven", "temperature_unit": "C"},
    }
    assert entry.runtime_data.coordinators["test-fridge"].device["temperature_unit"] == "F"
    assert entry.runtime_data.coordinators["test-oven"].device["temperature_unit"] == "C"
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "38"
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "off"

    client.appliances.side_effect = ApiError("Appliance list unavailable")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.coordinators["test-fridge"].device["temperature_unit"] == "F"
    assert entry.runtime_data.coordinators["test-oven"].device["temperature_unit"] == "C"
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "38"


async def test_units_are_saved_even_if_status_fails(hass, loaded):
    entry, client, _, _, _ = loaded
    client.appliances.return_value = [Appliance("test-fridge", "Kitchen", "C")]
    client.state.side_effect = ApiError("Appliance unavailable")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.data["devices"]["test-fridge"]["temperature_unit"] == "C"

    client.appliances.side_effect = ApiError("Appliance list unavailable")
    client.state.side_effect = None
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.coordinators["test-fridge"].device["temperature_unit"] == "C"
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "38"


@pytest.mark.parametrize("loaded", ["F", "C", None], indirect=True)
async def test_appliance_list_outage_uses_cached_units(hass, loaded, caplog):
    entry, client, _, _, _ = loaded
    saved = dict(entry.data)
    unit = entry.runtime_data.coordinators["test-fridge"].device["temperature_unit"]
    client.appliances.side_effect = ApiError("Temporarily unavailable")
    client.state.return_value["air_filter_on"] = False
    client.state.reset_mock()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data == saved
    client.state.assert_awaited_once_with("test-fridge")
    assert entry.runtime_data.coordinators["test-fridge"].device["temperature_unit"] == unit
    temperature = hass.states.get("sensor.kitchen_refrigerator_setpoint")
    if unit in ("F", "C"):
        assert temperature.state == "38"
    else:
        assert temperature is None
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "off"
    assert hass.states.get("switch.kitchen_air_purification").state == "off"
    assert "using cached units where available" in caplog.text


async def test_cached_unit_warning_only_when_setup_proceeds(hass, loaded, caplog):
    entry, client, _, _, _ = loaded
    hass.config_entries.async_update_entry(
        entry,
        options={
            "devices": {
                **entry.data["devices"],
                "test-oven": {"name": "Wall oven", "temperature_unit": "F"},
            }
        },
    )
    client.appliances.side_effect = ApiError("Appliance list unavailable")
    recovered = False

    async def state(device_id):
        if not recovered or device_id == "test-oven":
            raise ApiError("Appliance unavailable")
        return client.state.return_value

    client.state.side_effect = state
    for _ in range(2):
        caplog.clear()
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert "using cached units" not in caplog.text

    recovered = True
    caplog.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.coordinators["test-fridge"].last_update_success
    assert not entry.runtime_data.coordinators["test-oven"].last_update_success
    warnings = [record for record in caplog.records if "using cached units" in record.getMessage()]
    assert len(warnings) == 1
    assert warnings[0].levelname == "WARNING"


@pytest.mark.parametrize("error", [RateLimited(300), InvalidAuth("Expired")])
async def test_metadata_failure_uses_setup_retry_or_reauth(hass, loaded, error):
    entry, client, _, _, _ = loaded
    client.appliances.side_effect = error
    client.state.reset_mock()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    client.state.assert_not_awaited()
    if isinstance(error, InvalidAuth):
        assert entry.state is ConfigEntryState.SETUP_ERROR
        assert (
            hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]["context"]["source"]
            == "reauth"
        )
    else:
        assert entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.parametrize("error", [ApiError("offline"), RateLimited(300)])
async def test_stream_failure_marks_entities_unavailable(hass, loaded, error):
    entry, client, updates, _, _ = loaded
    await updates.put(error)
    await hass.async_block_till_done()
    assert not entry.runtime_data.coordinators["test-fridge"].last_update_success
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "unavailable"
    client.state.assert_awaited_once()
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("error", "delay"),
    [
        (ApiError("Disconnected"), 30),
        (RateLimited(300), 300),
        pytest.param(RecursionError("nested"), 30, marks=pytest.mark.logs_errors),
    ],
)
async def test_reconnect_waits_then_recovers_from_push_without_polling(
    hass, loaded, monkeypatch, error, delay
):
    entry, client, updates, _, _ = loaded
    monkeypatch.setattr("custom_components.subzero.coordinator.random.uniform", lambda *_: 0)
    # Status reads would otherwise stand in for push while it reconnects.
    hass.config_entries.async_update_entry(entry, pref_disable_polling=True)
    await updates.put(error)
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=delay - 1))
    await hass.async_block_till_done()
    assert client.watched == [["test-fridge"]]
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=delay + 1))
    await hass.async_block_till_done()
    assert client.watched == [["test-fridge"], ["test-fridge"]]
    await updates.put(
        StateUpdate({"appliance_model": "ANOTHER-MODEL", "ref_set_temp": 39}, full=True)
    )
    await hass.async_block_till_done()
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "39"
    client.state.assert_awaited_once()


@pytest.mark.parametrize("stream_error", [False, True])
async def test_reopened_channel_refreshes_unavailable_state(
    hass, loaded, monkeypatch, stream_error
):
    entry, client, updates, _, _ = loaded
    monkeypatch.setattr("custom_components.subzero.coordinator.random.uniform", lambda *_: 0)
    error = ApiError("Disconnected")
    await updates.put(error if stream_error else ("test-fridge", error))
    await hass.async_block_till_done()
    if stream_error:
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
        await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "unavailable"
    client.state.return_value = {
        "appliance_model": "ANOTHER-MODEL",
        "ref_door_ajar": True,
        "ref_set_temp": 39,
        "ap_ssid": "private-network",
    }
    await updates.put(ChannelOpened())
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "39"
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    assert "ap_ssid" not in coordinator.data
    assert coordinator.push_stats["snapshots"] == 0
    assert coordinator.push_stats["updates"] == 0
    assert client.state.await_count == 2
    await updates.put(StateUpdate({"ref_door_ajar": False}, full=False))
    await updates.put(ChannelOpened())
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "off"
    assert client.state.await_count == 2


async def test_pushed_state_that_ends_an_outage_is_logged(hass, loaded, caplog):
    """A status read that ends one logs Home Assistant's "Fetching … data recovered"."""
    caplog.set_level(logging.INFO, logger="custom_components.subzero.coordinator")
    _, client, updates, _, _ = loaded
    recovered = (
        "custom_components.subzero.coordinator",
        logging.INFO,
        "Kitchen is available again",
    )
    await updates.put(StateUpdate({"ref_door_ajar": True}, full=False))
    await hass.async_block_till_done()
    assert recovered not in caplog.record_tuples
    await updates.put(("test-fridge", ApiError("Disconnected")))
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "unavailable"
    await updates.put(StateUpdate({**client.state.return_value, "ref_door_ajar": False}, full=True))
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "off"
    assert caplog.record_tuples.count(recovered) == 1


async def test_failed_status_read_recovers_on_an_existing_push_connection(hass, loaded):
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    client.state.side_effect = [
        ApiError("Status timed out"),
        {"appliance_model": "ANOTHER-MODEL", "ref_door_ajar": True, "ref_set_temp": 39},
    ]
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "39"
    assert client.state.await_count == 3
    await updates.put(StateUpdate({"ref_door_ajar": False}, full=False))
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "off"
    assert client.state.await_count == 3
    assert client.watched == [["test-fridge"]]
    assert coordinator.push_stats["snapshots"] == 0


@pytest.mark.parametrize("cause", ["push_closed", "channel_error", "auth", "unloading"])
async def test_failed_status_read_leaves_recovery_to_the_connection(hass, loaded, cause):
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    if cause == "push_closed":
        client.push_connected = False
    elif cause == "channel_error":
        await updates.put(("test-fridge", ApiError("Channel closed")))
        await hass.async_block_till_done()
    elif cause == "unloading":
        entry.mock_state(hass, ConfigEntryState.UNLOAD_IN_PROGRESS)
    client.state.side_effect = InvalidAuth("Expired") if cause == "auth" else ApiError("Failed")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    entry.mock_state(hass, ConfigEntryState.LOADED)
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "unavailable"
    assert client.state.await_count == 2


async def test_failed_setup_read_leaves_recovery_to_setup_retry(hass, loaded):
    entry, client, _, _, _ = loaded
    client.state.side_effect = ApiError("Status timed out")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert client.state.await_count == 2


async def test_recovery_preserves_incoming_updates_and_other_appliances(hass, oven_loaded):
    entry, client, updates = oven_loaded
    reading = asyncio.Event()
    release = asyncio.Event()

    async def state(device_id):
        assert device_id == "test-oven"
        reading.set()
        await release.wait()
        return {"appliance_model": "SO3050PMSP", "cav_light_on": False}

    client.state.reset_mock(side_effect=True)
    client.state.side_effect = state
    await updates.put(("test-oven", ApiError("Disconnected")))
    await updates.put(("test-oven", ChannelOpened()))
    await hass.async_block_till_done()
    assert reading.is_set()
    await updates.put(("test-oven", ChannelOpened()))
    await updates.put(StateUpdate({"ref_door_ajar": True}, full=False))
    await updates.put(("test-oven", StateUpdate({"cav_light_on": True}, full=False)))
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"
    assert hass.states.get("switch.wall_oven_oven_light").state == "unavailable"
    client.state.assert_awaited_once_with("test-oven")
    release.set()
    await hass.async_block_till_done()
    assert hass.states.get("switch.wall_oven_oven_light").state == "on"
    assert hass.states.get("sensor.wall_oven_oven_temperature").state == "unavailable"
    assert entry.runtime_data.coordinators["test-oven"].push_stats["snapshots"] == 0


async def test_canceling_one_recovery_does_not_block_other_appliance_updates(hass, oven_loaded):
    _, client, updates = oven_loaded
    reading = asyncio.Event()
    canceling = asyncio.Event()
    cleanup = asyncio.Event()

    async def state(device_id):
        assert device_id == "test-oven"
        reading.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            canceling.set()
            await cleanup.wait()
            raise

    client.state.side_effect = state
    await updates.put(("test-oven", ApiError("Disconnected")))
    await updates.put(("test-oven", ChannelOpened()))
    await reading.wait()
    try:
        await updates.put(("test-oven", ApiError("Channel lost")))
        await canceling.wait()
        await updates.put(StateUpdate({"ref_door_ajar": True}, full=False))
        await hass.async_block_till_done()
        assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"
        assert hass.states.get("switch.wall_oven_oven_light").state == "unavailable"
    finally:
        cleanup.set()
        await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("error", "delay"),
    [
        (ApiError("Offline"), 30),
        (RateLimited(300), 300),
        pytest.param(ValueError("Unexpected"), 30, marks=pytest.mark.logs_errors),
    ],
)
async def test_failed_recovery_retries_with_backoff(hass, loaded, monkeypatch, error, delay):
    _, client, updates, _, _ = loaded
    monkeypatch.setattr("custom_components.subzero.coordinator.random.uniform", lambda *_: 0)
    client.state.reset_mock()
    client.state.side_effect = [
        error,
        {"appliance_model": "ANOTHER-MODEL", "ref_door_ajar": True},
    ]
    await updates.put(("test-fridge", ApiError("Disconnected")))
    await updates.put(ChannelOpened())
    await hass.async_block_till_done()
    client.state.assert_awaited_once()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "unavailable"
    await updates.put(StateUpdate({"ref_door_ajar": False}, full=False))
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=delay - 1))
    await hass.async_block_till_done()
    client.state.assert_awaited_once()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=delay + 1))
    await hass.async_block_till_done()
    assert client.state.await_count == 2
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"


@pytest.mark.parametrize("finish", ["snapshot", "disconnect", "channel_error", "unload"])
async def test_recovery_cannot_overwrite_newer_state_or_outlive_connection(hass, loaded, finish):
    entry, client, updates, _, _ = loaded
    reading = asyncio.Event()
    cancelled = asyncio.Event()

    async def state(device_id):
        reading.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    client.state.side_effect = state
    await updates.put(("test-fridge", ApiError("Disconnected")))
    await updates.put(ChannelOpened())
    await hass.async_block_till_done()
    assert reading.is_set()
    if finish == "unload":
        await hass.config_entries.async_unload(entry.entry_id)
    elif finish == "snapshot":
        await updates.put(
            StateUpdate({"appliance_model": "ANOTHER-MODEL", "ref_door_ajar": True}, full=True)
        )
    else:
        error = ApiError("Disconnected again")
        await updates.put(error if finish == "disconnect" else ("test-fridge", error))
    async with asyncio.timeout(1):
        await cancelled.wait()
    await hass.async_block_till_done()
    assert cancelled.is_set()
    if finish != "unload":
        assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == (
            "on" if finish == "snapshot" else "unavailable"
        )


async def test_recovery_auth_failure_starts_reauthentication(hass, loaded):
    entry, client, updates, _, _ = loaded
    client.state.side_effect = InvalidAuth("Expired")
    await updates.put(("test-fridge", ApiError("Disconnected")))
    await updates.put(ChannelOpened())
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "unavailable"
    context = hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]["context"]
    assert context["source"] == "reauth"
    assert context["entry_id"] == entry.entry_id
    client.state.reset_mock()
    await updates.put(StateUpdate({"ref_door_ajar": True}, full=False))
    await updates.put(ChannelOpened())
    await hass.async_block_till_done()
    client.state.assert_not_awaited()


async def test_a_full_live_update_service_is_retried_after_its_own_wait(hass, tokens, monkeypatch):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data={
            "tokens": token_state(tokens),
            "devices": {"test-fridge": {"name": "Kitchen", "temperature_unit": "F"}},
        },
    )
    entry.add_to_hass(hass)
    errors = [
        ApiError("Disconnected"),
        ConnectionLimitReached(150),
        ConnectionLimitReached(130),
        ApiError("Disconnected"),
    ]
    delays = []

    async def watch(device_ids):
        raise errors[len(delays)]
        yield

    async def sleep(delay):
        delays.append(delay)
        if len(delays) == len(errors):
            raise asyncio.CancelledError

    account = SubZeroAccount(hass, entry, SimpleNamespace(watch=watch))
    monkeypatch.setattr(
        "custom_components.subzero.coordinator.random", SimpleNamespace(uniform=lambda *_: 0)
    )
    monkeypatch.setattr(
        "custom_components.subzero.coordinator.asyncio", SimpleNamespace(sleep=sleep)
    )
    with pytest.raises(asyncio.CancelledError):
        await account.listen()
    # Its waits are already random and don't make the others longer.
    assert delays == [30, 150, 130, 60]


@pytest.mark.parametrize("rate_limited", [False, True])
@pytest.mark.parametrize(
    ("lifetimes", "expected"),
    [
        ([1] * 7, [30, 60, 120, 240, 480, 900, 900]),
        ([181] * 3, [30, 30, 30]),
        ([1, 1, 181, 1], [30, 60, 30, 60]),
    ],
)
async def test_reconnect_backoff_uses_lifetime_without_events(
    hass, tokens, monkeypatch, rate_limited, lifetimes, expected
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data={
            "tokens": token_state(tokens),
            "devices": {"test-fridge": {"name": "Kitchen", "temperature_unit": "F"}},
        },
    )
    entry.add_to_hass(hass)
    now = 0
    delays = []

    async def watch(device_ids):
        nonlocal now
        now += lifetimes[len(delays)]
        raise RateLimited(75) if rate_limited else ApiError("Disconnected")
        yield

    async def sleep(delay):
        delays.append(delay)
        if len(delays) == len(lifetimes):
            raise asyncio.CancelledError

    account = SubZeroAccount(hass, entry, SimpleNamespace(watch=watch))
    monkeypatch.setattr(
        "custom_components.subzero.coordinator.time", SimpleNamespace(monotonic=lambda: now)
    )
    monkeypatch.setattr(
        "custom_components.subzero.coordinator.random", SimpleNamespace(uniform=lambda *_: 0)
    )
    monkeypatch.setattr(
        "custom_components.subzero.coordinator.asyncio", SimpleNamespace(sleep=sleep)
    )
    with pytest.raises(asyncio.CancelledError):
        await account.listen()
    assert delays == [max(delay, 75) if rate_limited else delay for delay in expected]


@pytest.mark.parametrize("rate_limited", [False, True])
@pytest.mark.parametrize(
    ("connections", "expected"),
    [
        # How long each connection lasted, and whether it delivered anything.
        ([(181, True)] * 3, [0, 0, 0]),
        ([(181, True), (1, False), (1, False), (181, True)], [0, 30, 60, 0]),
        ([(1, True), (1, True)], [30, 60]),
    ],
)
async def test_losing_a_working_connection_reconnects_at_once(
    hass, tokens, monkeypatch, rate_limited, connections, expected
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data={
            "tokens": token_state(tokens),
            "devices": {"test-fridge": {"name": "Kitchen", "temperature_unit": "F"}},
        },
    )
    entry.add_to_hass(hass)
    now = 0
    delays = []

    async def watch(device_ids):
        nonlocal now
        lifetime, delivers = connections[len(delays)]
        if delivers:
            yield "test-fridge", ChannelOpened()
        now += lifetime
        raise RateLimited(75) if rate_limited else ApiError("Disconnected")

    async def sleep(delay):
        delays.append(delay)
        if len(delays) == len(connections):
            raise asyncio.CancelledError

    account = SubZeroAccount(hass, entry, SimpleNamespace(watch=watch))
    monkeypatch.setattr(
        "custom_components.subzero.coordinator.time", SimpleNamespace(monotonic=lambda: now)
    )
    monkeypatch.setattr(
        "custom_components.subzero.coordinator.random", SimpleNamespace(uniform=lambda *_: 0)
    )
    monkeypatch.setattr(
        "custom_components.subzero.coordinator.asyncio", SimpleNamespace(sleep=sleep)
    )
    with pytest.raises(asyncio.CancelledError):
        await account.listen()
    assert delays == [max(delay, 75) if rate_limited else delay for delay in expected]


async def test_dropped_connection_keeps_appliances_available_while_reconnecting(
    hass, loaded, monkeypatch, caplog
):
    entry, client, updates, _, _ = loaded
    caplog.set_level(logging.INFO, logger="custom_components.subzero")
    monkeypatch.setattr("custom_components.subzero.coordinator.random.uniform", lambda *_: 0)
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    # The live reporting sensor reads push_connected when listeners are told.
    notified = []
    coordinator.async_add_listener(lambda: notified.append(client.push_connected))
    await updates.put(StateUpdate({"ref_set_temp": 39}, full=False))
    await updates.put(ApiError("Sub-Zero's notification connection disconnected."))
    await hass.async_block_till_done()
    assert coordinator.last_update_success
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "39"
    assert notified[-1] is False
    assert caplog.text.count("Lost Sub-Zero's notification connection") == 1
    assert "Error requesting" not in caplog.text
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done()
    assert len(client.watched) == 2
    await updates.put(
        StateUpdate(
            {"appliance_model": "ANOTHER-MODEL", "ref_set_temp": 40, "ref_door_ajar": True},
            full=True,
        )
    )
    await hass.async_block_till_done()
    assert "Sub-Zero's notification connection is back after" in caplog.text
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=PUSH_LOSS_GRACE + 2))
    await hass.async_block_till_done()
    assert coordinator.last_update_success
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "40"
    assert "Error requesting" not in caplog.text
    client.state.assert_awaited_once()


@pytest.mark.parametrize("reconnect", ["fails", "connects_silently", "opens_channel"])
async def test_without_polling_appliances_stay_available_only_for_the_grace_period(
    hass, loaded, monkeypatch, reconnect
):
    entry, client, updates, _, _ = loaded
    monkeypatch.setattr("custom_components.subzero.coordinator.random.uniform", lambda *_: 0)
    hass.config_entries.async_update_entry(entry, pref_disable_polling=True)
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    await updates.put(StateUpdate({"ref_set_temp": 39}, full=False))
    await updates.put(ApiError("Disconnected"))
    if reconnect == "fails":
        await updates.put(RateLimited(300))
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done()
    assert len(client.watched) == 2
    if reconnect == "opens_channel":
        await updates.put(ChannelOpened())
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=PUSH_LOSS_GRACE - 2))
    await hass.async_block_till_done()
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "39"
    # Until push confirms the state, live reporting shows it isn't current.
    assert not coordinator.push_current
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=PUSH_LOSS_GRACE + 2))
    await hass.async_block_till_done()
    client.state.assert_awaited_once()
    if reconnect == "opens_channel":
        # Its channel opened again, so updates arrive from here.
        assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "39"
        assert coordinator.push_current
        return
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "unavailable"
    if reconnect == "fails":
        assert isinstance(coordinator.last_exception, RateLimited)


async def test_status_reads_keep_appliances_available_while_push_is_down(
    hass, loaded, monkeypatch, caplog
):
    entry, client, updates, _, _ = loaded
    caplog.set_level(logging.INFO, logger="custom_components.subzero")
    monkeypatch.setattr("custom_components.subzero.coordinator.random.uniform", lambda *_: 0)
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    await updates.put(StateUpdate({"ref_set_temp": 39}, full=False))
    await updates.put(ApiError("Disconnected"))
    # The service stays full, so each reconnect waits.
    await updates.put(RateLimited(300))
    await hass.async_block_till_done()
    assert "appliances stay available while status reads work" in caplog.text
    await fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    assert len(client.watched) == 2
    assert not client.push_connected
    # A read every minute stands in for push, each keeping the state for two more.
    for reads in (2, 3, 4):
        await fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
        assert client.state.await_count == reads
        assert coordinator.last_update_success
        assert not coordinator.push_current
    assert coordinator.push_stats["outage_reads"] == 3
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "38"
    assert "Error requesting" not in caplog.text
    # A read that fails makes the appliance unavailable; the next one that works restores it.
    client.state.side_effect = ApiError("Status timed out")
    await fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "unavailable"
    client.state.side_effect = None
    await fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "38"
    # Push returns, and its snapshot confirms the state, so the reads stop.
    await fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=301))
    assert len(client.watched) == 3
    await updates.put(
        StateUpdate({"appliance_model": "ANOTHER-MODEL", "ref_set_temp": 40}, full=True)
    )
    await hass.async_block_till_done()
    assert coordinator.push_current
    reads = client.state.await_count
    for _ in range(3):
        await fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    assert client.state.await_count == reads
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "40"


async def test_a_read_after_the_channel_reopens_confirms_the_state(hass, loaded, monkeypatch):
    entry, client, updates, _, _ = loaded
    monkeypatch.setattr("custom_components.subzero.coordinator.random.uniform", lambda *_: 0)
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    await updates.put(StateUpdate({"ref_set_temp": 39}, full=False))
    await updates.put(ApiError("Disconnected"))
    await hass.async_block_till_done()
    await fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    # The channel opens on the new connection, but no snapshot comes.
    await updates.put(ChannelOpened())
    await hass.async_block_till_done()
    assert not coordinator.push_current
    await fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    assert client.state.await_count == 2
    assert coordinator.push_current
    for _ in range(3):
        await fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    assert client.state.await_count == 2
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "38"


async def test_status_reads_restore_an_appliance_while_push_never_connects(
    hass, loaded, monkeypatch
):
    entry, client, updates, _, _ = loaded
    monkeypatch.setattr("custom_components.subzero.coordinator.random.uniform", lambda *_: 0)
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    # The first connection delivered nothing, so its state came from setup's read.
    await updates.put(RateLimited(600))
    await hass.async_block_till_done()
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "unavailable"
    await fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "38"
    await fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    assert coordinator.last_update_success
    assert coordinator.push_stats["outage_reads"] == 3


async def test_a_full_live_update_service_at_startup_keeps_appliances_available(
    hass, tokens, caplog
):
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=6,
        title="Account",
        data={
            "tokens": token_state(tokens),
            "devices": {"test-fridge": {"name": "Kitchen", "temperature_unit": "F"}},
        },
    )
    entry.add_to_hass(hass)

    async def watch(device_ids):
        raise ConnectionLimitReached(150)
        yield

    with patch("custom_components.subzero.SubZeroClient") as factory:
        client = factory.return_value
        client.tokens = token_state(tokens)
        client.push_connected = False
        client.notification_stats = {"received": 0, "last_received": None}
        client.last_message_at = None
        client.appliances = AsyncMock(return_value=[Appliance("test-fridge", "Kitchen", "F")])
        client.state = AsyncMock(
            return_value={"appliance_model": "ANOTHER-MODEL", "ref_set_temp": 38}
        )
        client.appliance_faults = AsyncMock(return_value=[])
        client.watch = watch
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "38"
        # Nothing was known to go stale, so nothing is reported before the read.
        assert "Error requesting" not in caplog.text
        for reads in (2, 3, 4):
            await fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
            assert client.state.await_count == reads
            assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "38"
        await hass.config_entries.async_unload(entry.entry_id)


async def test_a_refused_sign_in_stops_the_outage_reads(hass, loaded, monkeypatch):
    entry, client, updates, _, _ = loaded
    monkeypatch.setattr("custom_components.subzero.coordinator.random.uniform", lambda *_: 0)
    await updates.put(StateUpdate({"ref_set_temp": 39}, full=False))
    await updates.put(ApiError("Disconnected"))
    await updates.put(RateLimited(900))
    await hass.async_block_till_done()
    await fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    client.state.side_effect = InvalidAuth("Sign in again")
    await fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    assert client.state.await_count == 2
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "unavailable"
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]["context"]["source"] == (
        "reauth"
    )
    for _ in range(3):
        await fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    assert client.state.await_count == 2


async def test_turning_off_polling_turns_off_the_outage_reads(hass, loaded, monkeypatch):
    entry, client, updates, _, _ = loaded
    monkeypatch.setattr("custom_components.subzero.coordinator.random.uniform", lambda *_: 0)
    hass.config_entries.async_update_entry(entry, pref_disable_polling=True)
    await updates.put(RateLimited(600))
    await hass.async_block_till_done()
    for _ in range(3):
        await fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    client.state.assert_awaited_once()
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "unavailable"


async def test_grace_does_not_apply_while_setting_up(hass, loaded):
    entry, client, updates, _, _ = loaded
    await updates.put(StateUpdate({"ref_set_temp": 39}, full=False))
    await hass.async_block_till_done()
    entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    await updates.put(ApiError("Disconnected"))
    await hass.async_block_till_done()
    entry.mock_state(hass, ConfigEntryState.LOADED)
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "unavailable"


async def test_check_without_push_reads_status_instead_of_reopening(hass, loaded):
    entry, client, _, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    client.push_connected = False
    client.state.return_value = {
        "appliance_model": "ANOTHER-MODEL",
        "ref_set_temp": 38,
        "ref_door_ajar": True,
    }
    await coordinator.async_check_now()
    client.open_channel.assert_not_awaited()
    assert client.state.await_count == 2
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"
    assert coordinator.recent_checks[-1]["result"] == "disconnected"
    assert coordinator.push_stats["channel_reopens"] == 0
    assert coordinator.push_stats["silent_channels"] == 0
    client.renew_connection.assert_not_called()


async def test_check_without_push_counts_nothing_against_push(hass, loaded):
    """Push can't report what changed while it was down, before or after it reconnects."""
    entry, client, updates, _, _ = loaded
    coordinator = entry.runtime_data.coordinators["test-fridge"]
    client.push_connected = False
    client.state.return_value = {**client.state.return_value, "ref_door_ajar": True}
    await coordinator.async_check_now()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"
    client.push_connected = True
    # The snapshot when push is back: the door closed again meanwhile.
    await updates.put(StateUpdate({**client.state.return_value, "ref_door_ajar": False}, full=True))
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "off"
    assert coordinator.push_stats["check_reads"] == 0
    assert coordinator.push_stats["missed_updates"] == 0
    assert coordinator.unpushed_changes == {}


async def test_expired_login_starts_reauthentication(hass, loaded):
    entry, _, updates, _, _ = loaded
    await updates.put(InvalidAuth("Sign in again"))
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert len(flows) == 1
    assert flows[0]["context"]["source"] == "reauth"
    assert flows[0]["context"]["entry_id"] == entry.entry_id


async def test_invalid_stored_tokens_start_reauthentication(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=3,
        data={
            "tokens": {"access_token": None, "refresh_token": "test-refresh"},
            "devices": {"test-fridge": {"name": "Kitchen", "temperature_unit": "F"}},
        },
    )
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert len(flows) == 1
    assert flows[0]["context"]["source"] == "reauth"
    assert flows[0]["context"]["entry_id"] == entry.entry_id


async def test_configure_adds_appliances_with_the_saved_login(hass, loaded):
    entry, client, updates, _, _ = loaded
    registry = er.async_get(hass)
    original = registry.async_get("binary_sensor.kitchen_refrigerator_door")
    states = {
        "test-fridge": client.state.return_value,
        "test-oven": {"appliance_model": "OTHER-OVEN", "service_required": False, "unit_on": True},
    }
    client.state.side_effect = lambda device_id: states[device_id]
    with patch("custom_components.subzero.config_flow.SubZeroLogin.login") as login:
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["data_schema"]({})["device_ids"] == ["test-fridge"]
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"device_ids": ["test-fridge", "test-oven"]}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    login.assert_not_awaited()
    assert client.appliances.await_count == 3
    assert client.watched == [["test-fridge"], ["test-fridge", "test-oven"]]
    assert registry.async_get(original.entity_id).id == original.id
    assert len(dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)) == 2
    await updates.put(("test-oven", StateUpdate({"service_required": True}, full=False)))
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.wall_oven_service_required").state == "on"
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "off"


async def test_deselecting_removes_only_that_appliance(hass, loaded):
    entry, client, _, _, _ = loaded
    first = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        first["flow_id"], {"device_ids": ["test-fridge", "test-oven"]}
    )
    await hass.async_block_till_done()
    registry = dr.async_get(hass)
    original = registry.async_get_device_by_identifier((DOMAIN, "test-fridge"), entry.entry_id)
    second = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        second["flow_id"], {"device_ids": ["test-fridge"]}
    )
    await hass.async_block_till_done()
    assert (
        registry.async_get_device_by_identifier((DOMAIN, "test-fridge"), entry.entry_id).id
        == original.id
    )
    assert registry.async_get_device_by_identifier((DOMAIN, "test-oven"), entry.entry_id) is None
    assert all(
        entity.unique_id.startswith("test-fridge_")
        for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    )
    assert client.appliances.await_count == 5
    assert client.watched[-1] == ["test-fridge"]


async def test_empty_selection_stops_monitoring_but_keeps_account(hass, loaded):
    entry, client, _, _, _ = loaded
    result = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(result["flow_id"], {"device_ids": []})
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.coordinators == {}
    assert entry.data["tokens"]["user_id"] == "test-owner"
    assert client.watched == [["test-fridge"]]
    assert not dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)


@pytest.mark.parametrize("recover_from_read", [False, True])
async def test_one_offline_appliance_does_not_stop_another(hass, loaded, recover_from_read):
    entry, client, updates, _, _ = loaded
    good_state = client.state.return_value

    async def state(device_id):
        if device_id == "test-oven":
            raise ApiError("Appliance unavailable")
        return good_state

    client.state.side_effect = state
    result = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {"device_ids": ["test-fridge", "test-oven"]}
    )
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert not entry.runtime_data.coordinators["test-oven"].last_update_success
    await updates.put(("test-oven", ApiError("Channel unavailable")))
    await updates.put(StateUpdate({"ref_door_ajar": True}, full=False))
    await updates.put(("test-oven", StateUpdate({"cav_light_on": True}, full=False)))
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "on"
    oven = entry.runtime_data.coordinators["test-oven"]
    assert not oven.last_update_success
    assert oven.push_stats["updates"] == 1
    recovered_state = {"appliance_model": "OTHER-OVEN", "service_required": False}
    if recover_from_read:
        client.state.side_effect = None
        client.state.return_value = recovered_state
        await updates.put(("test-oven", ChannelOpened()))
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=36))
    else:
        await updates.put(("test-oven", StateUpdate(recovered_state, full=True)))
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.wall_oven_service_required").state == "off"
    assert oven.push_stats["snapshots"] == (0 if recover_from_read else 1)


async def test_v1_upgrade_enables_integration_disabled_entities(hass, tokens):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Kitchen",
        unique_id="test-fridge",
        data={"device_id": "test-fridge", "temperature_unit": "F", "tokens": token_state(tokens)},
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    night_ice = registry.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        "test-fridge_night_ice_on",
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
        suggested_object_id="custom_night_ice",
    )
    wifi = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "test-fridge_ap_rssi",
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.USER,
        suggested_object_id="custom_wifi",
    )
    with (
        patch(
            "custom_components.subzero.api.SubZeroClient.appliances",
            return_value=[Appliance("test-fridge", "Kitchen", "F")],
        ),
        patch(
            "custom_components.subzero.api.SubZeroClient.state",
            return_value={
                "appliance_model": "CL4850UFDID",
                "night_ice_on": True,
                "ap_rssi": -50,
                "sabbath_on": False,
                "high_use_on": False,
                "short_vacation_on": False,
                "long_vacation_on": False,
            },
        ),
        patch(
            "custom_components.subzero.api.SubZeroClient.appliance_faults",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch("custom_components.subzero.coordinator.SubZeroAccount.listen"),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert registry.async_get(night_ice.entity_id).id == night_ice.id
        assert registry.async_get(night_ice.entity_id).disabled_by is None
        assert hass.states.get(night_ice.entity_id).state == "on"
        assert registry.async_get(wifi.entity_id).disabled_by is er.RegistryEntryDisabler.USER
        modes = [
            entity
            for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
            if entity.entity_id != wifi.entity_id and entity.domain == "binary_sensor"
        ]
        assert all(entity.disabled_by is None for entity in modes)
        await hass.config_entries.async_unload(entry.entry_id)


@pytest.fixture
async def oven_loaded(hass, loaded):
    entry, client, updates, _, _ = loaded
    fridge = client.state.return_value
    oven = {
        "appliance_model": "SO3050PMSP",
        "version": {"fw": "2.27"},
        "cav_temp": 0,
        "cav_set_temp": 0,
        "cav_probe_temp": 0,
        "cav_probe_set_temp": 0,
        "cav_door_ajar": False,
        "cav_unit_on": False,
        "cav_at_set_temp": False,
        "cav_light_on": False,
        "cav_remote_ready": False,
        "cav_probe_on": False,
        "cav_probe_at_set_temp": False,
        "cav_gourmet_mode_on": False,
        "cav_cook_timer_complete": False,
        "kitchen_timer_active": False,
        "kitchen_timer_complete": False,
        "kitchen_timer2_active": False,
        "kitchen_timer2_complete": False,
        "sabbath_on": False,
        "service_required": False,
        "ap_rssi": -60,
        "ap_ssid": "private-network",
        "remote_svc_reg_token": "private-token",
        "cav_unrecognized_property": True,
    }
    client.state.side_effect = lambda device_id: oven if device_id == "test-oven" else fridge
    result = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {"device_ids": ["test-fridge", "test-oven"]}
    )
    await hass.async_block_till_done()
    return entry, client, updates


async def test_oven_entities_follow_the_reported_snapshot(hass, oven_loaded):
    entry, _, _ = oven_loaded
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, "test-oven"), entry.entry_id
    )
    assert device.manufacturer == "Wolf"
    assert device.model == "SO3050PMSP"
    entities = er.async_entries_for_device(
        er.async_get(hass), device.id, include_disabled_entities=True
    )
    assert len(entities) == 26
    assert {entity.unique_id for entity in entities if entity.disabled_by is not None} == {
        "test-oven_live_reporting_mode",
    }
    assert hass.states.get("switch.wall_oven_oven_light").state == "off"
    assert hass.states.get("binary_sensor.wall_oven_cooking").state == "off"
    assert hass.states.get("binary_sensor.wall_oven_kitchen_timer_2_active").state == "off"
    assert hass.states.get("sensor.wall_oven_oven_temperature").state == "unknown"
    assert hass.states.get("sensor.wall_oven_oven_setpoint").state == "unknown"
    assert hass.states.get("sensor.wall_oven_probe_temperature").state == "unknown"
    assert hass.states.get("sensor.wall_oven_probe_setpoint").state == "unknown"
    assert hass.states.get("number.wall_oven_probe_target_temperature").state == "unavailable"
    assert hass.states.get("sensor.wall_oven_refrigerator_setpoint") is None
    data = entry.runtime_data.coordinators["test-oven"].data
    assert "ap_ssid" not in data
    assert "remote_svc_reg_token" not in data
    assert "cav_unrecognized_property" not in data


async def test_oven_push_updates_leave_the_fridge_alone(hass, oven_loaded):
    _, client, updates = oven_loaded
    reads = client.state.await_count
    await updates.put(
        (
            "test-oven",
            StateUpdate(
                {
                    "cav_unit_on": True,
                    "cav_temp": 320,
                    "cav_set_temp": 350,
                    "cav_light_on": True,
                    "cav_door_ajar": True,
                    "cav_probe_on": True,
                    "cav_probe_temp": 125,
                    "cav_probe_set_temp": 145,
                    "kitchen_timer_active": True,
                },
                full=False,
            ),
        )
    )
    await hass.async_block_till_done()
    temperature = hass.states.get("sensor.wall_oven_oven_temperature")
    assert temperature.state == "320"
    assert temperature.attributes["unit_of_measurement"] == "°F"
    assert temperature.attributes["state_class"] == "measurement"
    assert hass.states.get("sensor.wall_oven_oven_setpoint").state == "350"
    assert hass.states.get("sensor.wall_oven_probe_temperature").state == "125"
    assert hass.states.get("sensor.wall_oven_probe_setpoint").state == "145"
    assert hass.states.get("binary_sensor.wall_oven_cooking").state == "on"
    assert hass.states.get("switch.wall_oven_oven_light").state == "on"
    assert hass.states.get("binary_sensor.wall_oven_oven_door").state == "on"
    assert hass.states.get("binary_sensor.wall_oven_kitchen_timer_1_active").state == "on"
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "38"
    assert hass.states.get("binary_sensor.kitchen_refrigerator_door").state == "off"
    await updates.put(
        (
            "test-oven",
            StateUpdate({"cav_probe_on": False, "cav_temp": 0, "cav_set_temp": 0}, full=False),
        )
    )
    await hass.async_block_till_done()
    assert hass.states.get("sensor.wall_oven_oven_temperature").state == "unknown"
    assert hass.states.get("sensor.wall_oven_oven_setpoint").state == "unknown"
    assert hass.states.get("sensor.wall_oven_probe_temperature").state == "unknown"
    assert hass.states.get("sensor.wall_oven_probe_setpoint").state == "unknown"
    assert client.state.await_count == reads


async def test_oven_discovery_recovers_after_an_unavailable_snapshot(hass, oven_loaded):
    entry, client, updates = oven_loaded
    client.state.side_effect = ApiError("Still unavailable")
    registry = er.async_get(hass)
    original = registry.async_get("switch.wall_oven_oven_light")
    await updates.put(("test-oven", ApiError("Temporarily unavailable")))
    await hass.async_block_till_done()
    assert hass.states.get(original.entity_id).state == "unavailable"
    await updates.put(("test-oven", StateUpdate({"cav_light_on": True}, full=False)))
    await hass.async_block_till_done()
    assert hass.states.get(original.entity_id).state == "unavailable"
    await updates.put(
        (
            "test-oven",
            StateUpdate({"appliance_model": "SO3050PMSP", "cav_light_on": True}, full=True),
        )
    )
    await hass.async_block_till_done()
    assert hass.states.get(original.entity_id).state == "on"
    assert registry.async_get(original.entity_id).id == original.id
    assert entry.runtime_data.coordinators["test-oven"].last_update_success
    assert hass.states.get("sensor.wall_oven_oven_temperature").state == "unavailable"


@pytest.mark.parametrize("value", [True, "350", None])
async def test_oven_temperature_rejects_invalid_readings(hass, oven_loaded, value):
    _, _, updates = oven_loaded
    await updates.put(("test-oven", StateUpdate({"cav_temp": value}, full=False)))
    await hass.async_block_till_done()
    assert hass.states.get("sensor.wall_oven_oven_temperature").state in {"unknown", "unavailable"}


async def test_push_discovers_all_platforms_for_each_appliance(hass, oven_loaded):
    _, _, updates = oven_loaded
    expected = {
        "climate.wall_oven_lower_oven": "off",
        "sensor.wall_oven_lower_oven_temperature": "73",
        "switch.wall_oven_lower_oven_light": "off",
        "select.wall_oven_lower_oven_cooking_mode": "Bake",
        "number.wall_oven_kitchen_timer_1_duration": "0",
        "button.wall_oven_start_lower_oven": "unavailable",
    }
    assert all(hass.states.get(entity_id) is None for entity_id in expected)
    await updates.put(
        (
            "test-oven",
            StateUpdate(
                {
                    "cav2_set_temp": 350,
                    "cav2_temp": 73,
                    "cav2_unit_on": False,
                    "cav2_light_on": False,
                    "cav2_cook_mode": 1,
                    "cav2_remote_ready": False,
                    "kitchen_timer_end_time": None,
                },
                full=False,
            ),
        )
    )
    await hass.async_block_till_done()
    for entity_id, state in expected.items():
        assert hass.states.get(entity_id).state == state
    registry = er.async_get(hass)
    original = {entity_id: registry.async_get(entity_id).id for entity_id in expected}
    await updates.put(
        ("test-oven", StateUpdate({"cav2_temp": 100, "cav2_unit_on": True}, full=False))
    )
    await updates.put(StateUpdate({"frz_set_temp": 0}, full=False))
    await hass.async_block_till_done()
    assert hass.states.get("sensor.wall_oven_lower_oven_temperature").state == "100"
    assert hass.states.get("climate.kitchen_freezer").state == "cool"
    assert hass.states.get("number.kitchen_freezer_setpoint").state == "0"
    assert hass.states.get("sensor.kitchen_freezer_setpoint").state == "0"
    assert {entity_id: registry.async_get(entity_id).id for entity_id in expected} == original


DISCARDING_FRIDGE = {
    "appliance_model": "BI-36UFD",
    "appliance_type": "1.2.6.1",
    "ref_set_temp": 38,
    "frz_set_temp": 0,
    "ice_maker_on": True,
    "max_ice_on": False,
    "night_ice_on": False,
    "accent_light_level": 100,
    "sabbath_on": False,
}
DISCARDING_WINE = {
    "appliance_model": "DEU2450WDZ",
    "appliance_type": "1.14.1.0",
    "wine_set_temp": 55,
}


@pytest.mark.parametrize("cloud_appliance", [DISCARDING_FRIDGE], indirect=True)
async def test_properties_the_app_discards_are_ignored(hass, cloud_appliance):
    for update, full in (
        (None, False),
        ({"ice_maker_on": False, "accent_light_level": 110}, False),
        (DISCARDING_FRIDGE, True),
    ):
        if update is not None:
            await cloud_appliance.update(update, full=full)
        data = cloud_appliance.coordinator.data
        assert "ice_maker_on" not in data
        assert "accent_light_level" not in data
        assert data["max_ice_on"] is False
    await cloud_appliance.coordinator.async_refresh()
    assert "ice_maker_on" not in cloud_appliance.coordinator.data
    for entity_id in (
        "select.kitchen_accent_light",
        "select.kitchen_ice_maker",
        "binary_sensor.kitchen_ice_maker_enabled",
    ):
        assert hass.states.get(entity_id) is None


@pytest.mark.parametrize(
    "cloud_appliance",
    [{key: value for key, value in DISCARDING_FRIDGE.items() if key != "appliance_type"}],
    indirect=True,
)
async def test_a_reported_type_discards_stored_properties(hass, cloud_appliance):
    assert hass.states.get("select.kitchen_accent_light").state == "On"
    assert hass.states.get("select.kitchen_ice_maker").state == "On"
    assert hass.states.get("binary_sensor.kitchen_max_ice").state == "off"
    await cloud_appliance.update({"appliance_type": "1.2.6.1"})
    assert "accent_light_level" not in cloud_appliance.coordinator.data
    assert hass.states.get("select.kitchen_accent_light").state == "unavailable"
    assert hass.states.get("select.kitchen_ice_maker").state == "unavailable"
    assert hass.states.get("binary_sensor.kitchen_max_ice").state == "unavailable"


@pytest.mark.parametrize("cloud_appliance", [DISCARDING_FRIDGE], indirect=True)
async def test_upgrade_removes_entities_for_discarded_properties(hass, cloud_appliance):
    entry = cloud_appliance.entry
    registry = er.async_get(hass)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    stale = [
        registry.async_get_or_create(domain, DOMAIN, f"appliance_{key}", config_entry=entry)
        for domain, key in (
            ("select", "accent_light_level"),
            ("select", "ice_maker_mode"),
            ("binary_sensor", "ice_maker_on"),
            ("binary_sensor", "max_ice_on"),
            ("sensor", "max_ice_end_time"),
        )
    ]
    kept = registry.async_get_entity_id("number", DOMAIN, "appliance_ref_set_temp")
    assert kept is not None
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert all(registry.async_get(entity.entity_id) is None for entity in stale)
    assert registry.async_get(kept) is not None
    assert hass.states.get(kept).state not in ("unavailable", "unknown")


@pytest.mark.parametrize(
    "cloud_appliance",
    [{"appliance_model": "DEC1850CI", "appliance_type": "1.21.2.5", "winterize_on": True}],
    indirect=True,
)
async def test_ice_status_appears_without_reported_ice_power(hass, cloud_appliance):
    assert hass.states.get("sensor.kitchen_ice_maker_status").state == "Off"


@pytest.mark.parametrize("cloud_appliance", [DISCARDING_FRIDGE], indirect=True)
@pytest.mark.parametrize("reported", [{}, {"appliance_type": None}, {"appliance_type": "bad"}])
async def test_a_response_without_a_type_keeps_the_known_type(hass, cloud_appliance, reported):
    coordinator = cloud_appliance.coordinator
    cloud_appliance.state.pop("appliance_type")
    cloud_appliance.state.update(reported)
    await coordinator.async_refresh()
    assert coordinator.data["appliance_type"] == "1.2.6.1"
    assert "ice_maker_on" not in coordinator.data
    await cloud_appliance.update({"accent_light_level": 100, **reported})
    assert coordinator.data["appliance_type"] == "1.2.6.1"
    assert "accent_light_level" not in coordinator.data
    coordinator.async_set_update_error(ApiError("Offline"))
    untyped = {key: value for key, value in DISCARDING_FRIDGE.items() if key != "appliance_type"}
    await cloud_appliance.update({**untyped, **reported}, full=True)
    assert coordinator.last_update_success
    assert coordinator.data["appliance_type"] == "1.2.6.1"
    assert "accent_light_level" not in coordinator.data
    assert hass.states.get("select.kitchen_accent_light") is None


@pytest.mark.parametrize(
    ("cloud_appliance", "removed"),
    [
        ({**DISCARDING_WINE, "high_use_on": False}, True),
        ({**DISCARDING_WINE, "high_use_on": False, "sabbath_on": False}, False),
        ({**DISCARDING_WINE, "high_use_on": False, "sabbath_on": None}, False),
    ],
    indirect=["cloud_appliance"],
)
async def test_upgrade_removes_a_mode_select_left_without_modes(hass, cloud_appliance, removed):
    entry = cloud_appliance.entry
    registry = er.async_get(hass)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    mode = registry.async_get_or_create(
        "select", DOMAIN, "appliance_operating_mode", config_entry=entry
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert (registry.async_get(mode.entity_id) is None) is removed


DISCARDING_OVEN = {
    "appliance_model": "DO3050TE",
    "appliance_type": "1.15.2.4",
    "cav_set_temp": 350,
    "cav2_set_temp": 350,
    "cav2_probe_on": True,
    "cav2_probe_at_set_temp": False,
    "cav2_probe_within_10deg": False,
    "cav2_probe_temp": 120,
    "cav2_probe_set_temp": 160,
}


@pytest.mark.parametrize("cloud_appliance", [DISCARDING_OVEN], indirect=True)
async def test_a_discarded_probe_hides_its_entities(hass, cloud_appliance):
    entry = cloud_appliance.entry
    registry = er.async_get(hass)
    unique_ids = {
        f"appliance_{key}"
        for key in (
            "cav2_probe_on",
            "cav2_probe_at_set_temp",
            "cav2_probe_within_10deg",
            "cav2_probe_temp",
            "cav2_probe_set_temp",
        )
    }
    assert not [
        e
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        if e.unique_id in unique_ids
    ]
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    stale = [
        registry.async_get_or_create(
            domain, DOMAIN, "appliance_cav2_probe_set_temp", config_entry=entry
        )
        for domain in ("number", "sensor")
    ]
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert all(registry.async_get(entity.entity_id) is None for entity in stale)


@pytest.mark.parametrize(
    "cloud_appliance", [{**DISCARDING_FRIDGE, "appliance_type": "1.2.6.0"}], indirect=True
)
@pytest.mark.parametrize("pushed", [None, "bad", 7])
async def test_an_unusable_pushed_type_does_not_override_a_read(hass, cloud_appliance, pushed):
    coordinator = cloud_appliance.coordinator
    assert coordinator.data["ice_maker_on"] is True
    reading = asyncio.Event()
    release = asyncio.Event()

    async def slow_state(device_id):
        reading.set()
        await release.wait()
        return {**DISCARDING_FRIDGE, "appliance_type": "1.2.6.1"}

    cloud_appliance.client.state.side_effect = slow_state
    refresh = hass.async_create_task(coordinator.async_refresh())
    await reading.wait()
    coordinator.apply_update(StateUpdate({"appliance_type": pushed}, full=False))
    assert coordinator.data["appliance_type"] == "1.2.6.0"
    release.set()
    await refresh
    assert coordinator.data["appliance_type"] == "1.2.6.1"
    assert "ice_maker_on" not in coordinator.data
