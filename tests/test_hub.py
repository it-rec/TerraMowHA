"""Tests for the TerraMow hub and the lawn mower activity mapping."""

import asyncio
import json
import logging
import time
from unittest.mock import MagicMock

import pytest
from homeassistant.components.lawn_mower.const import LawnMowerActivity
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.terramow import TerraMowBasicData
from custom_components.terramow.hub import (
    ACTIVE_MISSION_DISPLAY_TIMEOUT,
    MAP_SAVE_DISPLAY_TIMEOUT,
    Mission,
    MissionState,
    SubMission,
    TerraMowHub,
)
from custom_components.terramow.lawn_mower import TerraMowLawnMowerEntity


def _make_hub() -> TerraMowHub:
    basic_data = TerraMowBasicData(host="192.0.2.10", password="secret")
    return TerraMowHub(basic_data, MagicMock())


def _feed_dp107(hub: TerraMowHub, **fields) -> None:
    asyncio.run(hub.on_mission_status(json.dumps(fields)))


def _feed_dp118(hub: TerraMowHub, int_value: int) -> None:
    asyncio.run(hub.on_map_save_progress(json.dumps({"int_value": int_value})))


def _allow_command(hub: TerraMowHub) -> None:
    """Rewind the rate limiter so the next command is accepted."""
    hub._last_control_time = time.monotonic() - 10


def test_hub_registers_itself_as_lawn_mower() -> None:
    hub = _make_hub()
    assert hub.basic_data.lawn_mower is hub


def test_mission_status_parsing() -> None:
    hub = _make_hub()
    _feed_dp107(
        hub,
        mission="MISSION_GLOBAL_CLEAN",
        sub_mission="SUB_MISSION_IDLE",
        state="MISSION_STATE_RUNNING",
        power_mode="POWER_MODE_RUNNING",
        has_error=False,
        is_saving_data=True,
        is_robot_navi_located=True,
    )
    assert hub.mission is Mission.MISSION_GLOBAL_CLEAN
    assert hub.mission_state is MissionState.MISSION_STATE_RUNNING
    assert hub.task_status["mission"] == "MISSION_GLOBAL_CLEAN"  # raw payload
    assert hub.is_saving_data is True
    assert hub.has_error is False
    assert hub.is_robot_navi_located is True
    assert hub.power_mode == "POWER_MODE_RUNNING"


def test_mission_status_invalid_enum_keeps_previous_value() -> None:
    hub = _make_hub()
    _feed_dp107(hub, mission="MISSION_GLOBAL_CLEAN", state="MISSION_STATE_RUNNING")
    _feed_dp107(hub, mission="MISSION_FROM_THE_FUTURE")
    # An unknown enum value (e.g. newer firmware) keeps the previous known
    # state instead of clobbering it with None
    assert hub.mission is Mission.MISSION_GLOBAL_CLEAN
    assert hub.mission_state is MissionState.MISSION_STATE_RUNNING


def test_display_mission_mirrors_raw_when_not_saving_map() -> None:
    hub = _make_hub()
    _feed_dp107(
        hub,
        mission="MISSION_GLOBAL_CLEAN",
        sub_mission="SUB_MISSION_IDLE",
        state="MISSION_STATE_RUNNING",
    )
    # Outside a map save the display values are exactly the raw ones.
    assert hub.display_sub_mission is SubMission.SUB_MISSION_IDLE
    assert hub.display_mission_state is MissionState.MISSION_STATE_RUNNING


def test_saving_map_shown_while_upload_incomplete() -> None:
    hub = _make_hub()
    _feed_dp107(
        hub,
        mission="MISSION_BUILD_MAP",
        sub_mission="SUB_MISSION_SAVING_MAP",
        state="MISSION_STATE_RUNNING",
    )
    _feed_dp118(hub, 40)
    # The save is genuinely in progress, so it must still be shown.
    assert hub.display_sub_mission is SubMission.SUB_MISSION_SAVING_MAP
    assert hub.display_mission_state is MissionState.MISSION_STATE_RUNNING


def test_saving_map_decays_to_idle_on_upload_complete() -> None:
    hub = _make_hub()
    _feed_dp107(
        hub,
        mission="MISSION_BUILD_MAP",
        sub_mission="SUB_MISSION_SAVING_MAP",
        state="MISSION_STATE_RUNNING",
    )
    _feed_dp118(hub, 100)
    # Issue #142: once the upload finishes the stale busy state decays to idle.
    assert hub.display_sub_mission is SubMission.SUB_MISSION_IDLE
    assert hub.display_mission_state is MissionState.MISSION_STATE_IDLE
    # The raw values (and the diagnostics payload) are preserved untouched.
    assert hub.sub_mission is SubMission.SUB_MISSION_SAVING_MAP
    assert hub.mission_state is MissionState.MISSION_STATE_RUNNING
    assert hub.task_status["sub_mission"] == "SUB_MISSION_SAVING_MAP"


def test_saving_map_decays_to_idle_after_timeout() -> None:
    hub = _make_hub()
    _feed_dp107(
        hub,
        mission="MISSION_BUILD_MAP",
        sub_mission="SUB_MISSION_SAVING_MAP",
        state="MISSION_STATE_RUNNING",
    )
    # No progress signal ever arrives; the timeout fallback still retires it.
    assert hub.display_sub_mission is SubMission.SUB_MISSION_SAVING_MAP
    hub._map_save_started_at = time.monotonic() - (MAP_SAVE_DISPLAY_TIMEOUT + 1)
    assert hub.display_sub_mission is SubMission.SUB_MISSION_IDLE
    assert hub.display_mission_state is MissionState.MISSION_STATE_IDLE


def test_repeated_saving_map_heartbeat_keeps_original_start() -> None:
    hub = _make_hub()
    _feed_dp107(
        hub,
        mission="MISSION_BUILD_MAP",
        sub_mission="SUB_MISSION_SAVING_MAP",
        state="MISSION_STATE_RUNNING",
    )
    started = hub._map_save_started_at
    assert started is not None
    # A second SAVING_MAP heartbeat must not restart the clock, or a chatty
    # firmware could keep pushing the timeout out forever.
    _feed_dp107(
        hub,
        mission="MISSION_BUILD_MAP",
        sub_mission="SUB_MISSION_SAVING_MAP",
        state="MISSION_STATE_RUNNING",
    )
    assert hub._map_save_started_at == started


def test_new_saving_map_episode_ignores_previous_completion() -> None:
    hub = _make_hub()
    _feed_dp107(
        hub,
        mission="MISSION_BUILD_MAP",
        sub_mission="SUB_MISSION_SAVING_MAP",
        state="MISSION_STATE_RUNNING",
    )
    _feed_dp118(hub, 100)
    assert hub.display_sub_mission is SubMission.SUB_MISSION_IDLE
    # Leave the save, then start a brand-new one: the stale 100 % from the first
    # episode must not make the second save look already finished.
    _feed_dp107(
        hub,
        mission="MISSION_GLOBAL_CLEAN",
        sub_mission="SUB_MISSION_IDLE",
        state="MISSION_STATE_RUNNING",
    )
    _feed_dp107(
        hub,
        mission="MISSION_GLOBAL_CLEAN",
        sub_mission="SUB_MISSION_SAVING_MAP",
        state="MISSION_STATE_RUNNING",
    )
    assert hub.display_sub_mission is SubMission.SUB_MISSION_SAVING_MAP
    assert hub.display_mission_state is MissionState.MISSION_STATE_RUNNING


def test_active_mission_idle_without_a_session() -> None:
    hub = _make_hub()
    assert hub.active_mission is Mission.MISSION_IDLE
    _feed_dp107(hub, mission="MISSION_IDLE", state="MISSION_STATE_IDLE")
    assert hub.active_mission is Mission.MISSION_IDLE


def test_active_mission_reports_the_running_job() -> None:
    hub = _make_hub()
    _feed_dp107(
        hub,
        mission="MISSION_GLOBAL_CLEAN",
        sub_mission="SUB_MISSION_IDLE",
        state="MISSION_STATE_RUNNING",
    )
    assert hub.active_mission is Mission.MISSION_GLOBAL_CLEAN


def test_active_mission_survives_mid_session_dock() -> None:
    # The darkness case from issue #142 (comment 4961842352): the mower returns
    # to the dock before finishing and the firmware resets the raw mission to
    # IDLE, but the active job should still read GLOBAL_CLEAN.
    hub = _make_hub()
    _feed_dp107(
        hub,
        mission="MISSION_GLOBAL_CLEAN",
        sub_mission="SUB_MISSION_IDLE",
        state="MISSION_STATE_RUNNING",
    )
    _feed_dp107(
        hub,
        mission="MISSION_IDLE",
        sub_mission="SUB_MISSION_IDLE",
        state="MISSION_STATE_IDLE",
        back_to_station_reason="BACK_TO_STATION_REASON_NONE",
    )
    assert hub.active_mission is Mission.MISSION_GLOBAL_CLEAN
    # The raw mission stays honest — only the derived view latches.
    assert hub.mission is Mission.MISSION_IDLE
    assert hub.task_status["mission"] == "MISSION_IDLE"


def test_active_mission_clears_on_completion() -> None:
    hub = _make_hub()
    _feed_dp107(hub, mission="MISSION_GLOBAL_CLEAN", state="MISSION_STATE_RUNNING")
    _feed_dp107(hub, mission="MISSION_GLOBAL_CLEAN", state="MISSION_STATE_COMPLETE")
    assert hub.active_mission is Mission.MISSION_IDLE
    # And a following idle frame must not re-latch the finished job.
    _feed_dp107(hub, mission="MISSION_IDLE", state="MISSION_STATE_IDLE")
    assert hub.active_mission is Mission.MISSION_IDLE


def test_active_mission_clears_on_abort() -> None:
    hub = _make_hub()
    _feed_dp107(hub, mission="MISSION_GLOBAL_CLEAN", state="MISSION_STATE_RUNNING")
    _feed_dp107(hub, mission="MISSION_GLOBAL_CLEAN", state="MISSION_STATE_ABORT")
    assert hub.active_mission is Mission.MISSION_IDLE


def test_active_mission_decays_after_safety_timeout() -> None:
    hub = _make_hub()
    _feed_dp107(hub, mission="MISSION_GLOBAL_CLEAN", state="MISSION_STATE_RUNNING")
    _feed_dp107(hub, mission="MISSION_IDLE", state="MISSION_STATE_IDLE")
    assert hub.active_mission is Mission.MISSION_GLOBAL_CLEAN
    # Once parked longer than the safety window, the latch releases so a
    # cancelled/parked session can't linger the way #142's stale fields did.
    hub._active_mow_idle_since = time.monotonic() - (ACTIVE_MISSION_DISPLAY_TIMEOUT + 1)
    assert hub.active_mission is Mission.MISSION_IDLE


def test_active_mission_replaced_by_a_new_job() -> None:
    hub = _make_hub()
    _feed_dp107(hub, mission="MISSION_GLOBAL_CLEAN", state="MISSION_STATE_RUNNING")
    _feed_dp107(hub, mission="MISSION_IDLE", state="MISSION_STATE_IDLE")
    _feed_dp107(
        hub, mission="MISSION_SELECT_REGION_CLEAN", state="MISSION_STATE_RUNNING"
    )
    assert hub.active_mission is Mission.MISSION_SELECT_REGION_CLEAN


def test_active_mission_persists_through_recharge() -> None:
    # A recharge mid-mow is an interruption, not the end of the job — the active
    # job should still show through it.
    hub = _make_hub()
    _feed_dp107(hub, mission="MISSION_GLOBAL_CLEAN", state="MISSION_STATE_RUNNING")
    _feed_dp107(hub, mission="MISSION_RECHARGE", state="MISSION_STATE_RUNNING")
    assert hub.active_mission is Mission.MISSION_GLOBAL_CLEAN


def test_mission_status_notifies_state_listeners() -> None:
    hub = _make_hub()
    listener = MagicMock()
    hub.register_state_listener(listener)
    _feed_dp107(hub, mission="MISSION_RECHARGE")
    listener.assert_called_once()


def test_failing_state_listener_does_not_break_others() -> None:
    hub = _make_hub()
    hub.register_state_listener(MagicMock(side_effect=RuntimeError("boom")))
    good = MagicMock()
    hub.register_state_listener(good)
    _feed_dp107(hub, mission="MISSION_RECHARGE")
    good.assert_called_once()


def test_publish_data_point() -> None:
    hub = _make_hub()
    hub.mqtt_client = MagicMock()
    hub.mqtt_client.is_connected.return_value = True
    hub.mqtt_client.publish.return_value.rc = 0
    hub.publish_data_point(103, {"seq": 1})
    topic, payload = hub.mqtt_client.publish.call_args.args
    assert topic == "data_point/103/app"
    assert json.loads(payload) == {"seq": 1}


def test_start_mowing_from_idle_sends_global_clean() -> None:
    hub = _make_hub()
    hub.mqtt_client = MagicMock()
    hub.mqtt_client.is_connected.return_value = True
    hub.mqtt_client.publish.return_value.rc = 0
    _allow_command(hub)
    hub.start_mowing()
    topic, payload = hub.mqtt_client.publish.call_args.args
    assert topic == "data_point/103/app"
    assert json.loads(payload)["mode"] == "START_MODE_GLOBAL_CLEAN"


def test_start_mowing_resumes_paused_job_via_dp106() -> None:
    hub = _make_hub()
    hub.mqtt_client = MagicMock()
    hub.mqtt_client.is_connected.return_value = True
    hub.mqtt_client.publish.return_value.rc = 0
    _feed_dp107(hub, mission="MISSION_GLOBAL_CLEAN", state="MISSION_STATE_PAUSE")
    _allow_command(hub)
    hub.start_mowing()
    topic, _payload = hub.mqtt_client.publish.call_args.args
    assert topic == "data_point/106/app"


def test_start_mowing_while_running_sends_nothing() -> None:
    hub = _make_hub()
    hub.mqtt_client = MagicMock()
    hub.mqtt_client.is_connected.return_value = True
    hub.mqtt_client.publish.return_value.rc = 0
    _feed_dp107(hub, mission="MISSION_GLOBAL_CLEAN", state="MISSION_STATE_RUNNING")
    _allow_command(hub)
    hub.start_mowing()
    hub.mqtt_client.publish.assert_not_called()


def test_dock_sends_return_command() -> None:
    hub = _make_hub()
    hub.mqtt_client = MagicMock()
    hub.mqtt_client.is_connected.return_value = True
    hub.mqtt_client.publish.return_value.rc = 0
    _allow_command(hub)
    hub.dock()
    topic, payload = hub.mqtt_client.publish.call_args.args
    assert topic == "data_point/103/app"
    assert json.loads(payload)["mode"] == "START_MODE_RETURN"


def test_command_rate_limit() -> None:
    hub = _make_hub()
    hub.mqtt_client = MagicMock()
    hub.mqtt_client.is_connected.return_value = True
    hub.mqtt_client.publish.return_value.rc = 0
    _allow_command(hub)
    hub.start_edge_trim()
    with pytest.raises(HomeAssistantError):
        hub.start_edge_trim()  # immediately again -> rate limited, raises
    assert hub.mqtt_client.publish.call_count == 1


@pytest.mark.parametrize(
    ("module", "expected"),
    [
        ({"control": 8}, 8),
        ({"control": "7"}, 7),
        ({"control": "v7"}, None),
        ({"control": True}, None),
        ({"control": 7.0}, None),
        ({}, None),
        ("not-a-dict", None),
    ],
)
def test_control_module_version_parsing(module: object, expected: int | None) -> None:
    hub = _make_hub()
    hub.basic_data.firmware_version = {"module": module}
    assert hub.control_module_version == expected


def test_control_module_version_without_firmware_report() -> None:
    hub = _make_hub()
    assert hub.control_module_version is None


@pytest.mark.parametrize("control", [7, "0"])
def test_edge_trim_rejected_below_control_version_8(control: object) -> None:
    hub = _make_hub()
    hub.mqtt_client = MagicMock()
    hub.basic_data.firmware_version = {"module": {"control": control}}
    _allow_command(hub)
    with pytest.raises(ServiceValidationError) as err:
        hub.start_edge_trim()
    assert err.value.translation_key == "edge_trim_unsupported_firmware"
    assert err.value.translation_placeholders == {"control_version": str(control)}
    hub.mqtt_client.publish.assert_not_called()
    # a rejected edge trim must not consume the rate-limit window
    assert time.monotonic() - hub._last_control_time >= 10


@pytest.mark.parametrize("module", [{"control": 8}, {"control": 9}, {}])
def test_edge_trim_allowed_at_or_above_control_version_8(module: object) -> None:
    """Control version 8 is the boundary; an unreported version stays allowed."""
    hub = _make_hub()
    hub.mqtt_client = MagicMock()
    hub.mqtt_client.is_connected.return_value = True
    hub.mqtt_client.publish.return_value.rc = 0
    hub.basic_data.firmware_version = {"module": module}
    _allow_command(hub)
    hub.start_edge_trim()
    topic, payload = hub.mqtt_client.publish.call_args.args[:2]
    assert topic == "data_point/103/app"
    assert json.loads(payload)["mode"] == "START_MODE_EDGE_TRIM_CLEAN"


def test_dp_callback_dispatch_and_unknown_dp_logging() -> None:
    hub = _make_hub()
    received = MagicMock()
    hub.register_callback(8, received)

    # run the thread->loop dispatch inline so the callback fires synchronously
    hub.hass.loop.call_soon_threadsafe = MagicMock(side_effect=lambda fn, *a: fn(*a))

    msg = MagicMock()
    msg.topic = "data_point/8/robot"
    msg.payload = b'{"int_value": 55}'
    hub.on_mqtt_message(None, None, msg)
    received.assert_called_with('{"int_value": 55}')

    unknown = MagicMock()
    unknown.topic = "data_point/199/robot"
    unknown.payload = b"{}"
    hub.on_mqtt_message(None, None, unknown)
    assert 199 in hub._seen_unknown_dp_ids

    # a repeat of a known-unknown dp logs the payload only at DEBUG (the
    # slice is guarded by isEnabledFor). Pin the logger level explicitly for
    # both branches: the ambient level differs between environments (CI runs
    # the suite with debug logging enabled), so relying on it makes branch
    # coverage non-deterministic.
    logger = logging.getLogger("custom_components.terramow.hub")
    previous_level = logger.level
    try:
        # Each delivery models the device republishing the same payload later,
        # not the broker redelivering one publish, so clear the duplicate
        # suppression memory before each (see MQTT_DUPLICATE_WINDOW).
        logger.setLevel(logging.DEBUG)
        hub._last_delivery.clear()
        hub.on_mqtt_message(None, None, unknown)
        logger.setLevel(logging.INFO)
        hub._last_delivery.clear()
        hub.on_mqtt_message(None, None, unknown)  # slice skipped, no log
    finally:
        logger.setLevel(previous_level)
    assert hub._unknown_dp_payloads[199] == "{}"


class _Activity:
    """Helper wiring a lawn mower entity to a hub without HA running."""

    def __init__(self) -> None:
        self.hub = _make_hub()
        self.entity = TerraMowLawnMowerEntity(self.hub.basic_data, MagicMock())

    def feed(self, **fields) -> LawnMowerActivity:
        _feed_dp107(self.hub, **fields)
        self.entity.update_activity_from_state()
        return self.entity.activity


def test_activity_mowing_when_clean_mission_runs() -> None:
    probe = _Activity()
    activity = probe.feed(
        mission="MISSION_GLOBAL_CLEAN",
        sub_mission="SUB_MISSION_IDLE",
        state="MISSION_STATE_RUNNING",
    )
    assert activity is LawnMowerActivity.MOWING


def test_activity_paused_in_flexible_station_wait() -> None:
    probe = _Activity()
    activity = probe.feed(
        mission="MISSION_GLOBAL_CLEAN",
        sub_mission="SUB_MISSION_FLEXIBLE_STATION_WAIT",
        state="MISSION_STATE_RUNNING",
    )
    assert activity is LawnMowerActivity.PAUSED


def test_activity_docked_while_saving_map() -> None:
    probe = _Activity()
    activity = probe.feed(
        mission="MISSION_BUILD_MAP",
        sub_mission="SUB_MISSION_SAVING_MAP",
        state="MISSION_STATE_RUNNING",
    )
    assert activity is LawnMowerActivity.DOCKED


def test_activity_returning_during_recharge() -> None:
    probe = _Activity()
    activity = probe.feed(
        mission="MISSION_RECHARGE",
        sub_mission="SUB_MISSION_RETURN_TO_BASE",
        state="MISSION_STATE_RUNNING",
    )
    expected = (
        LawnMowerActivity.RETURNING
        if hasattr(LawnMowerActivity, "RETURNING")
        else LawnMowerActivity.DOCKED
    )
    assert activity is expected


def test_activity_paused_when_mission_paused() -> None:
    probe = _Activity()
    activity = probe.feed(mission="MISSION_GLOBAL_CLEAN", state="MISSION_STATE_PAUSE")
    assert activity is LawnMowerActivity.PAUSED


def test_activity_error_on_device_fault() -> None:
    probe = _Activity()
    activity = probe.feed(
        mission="MISSION_GLOBAL_CLEAN",
        state="MISSION_STATE_RUNNING",
        has_error=True,
    )
    assert activity is LawnMowerActivity.ERROR


def test_has_active_error_combines_dp107_flag_and_dp116_list() -> None:
    hub = _make_hub()
    # neither signal set -> no active error, no codes
    assert hub.has_active_error is False
    assert hub.active_error_codes == []
    # dp_116 alone (dp_107 has_error stays false) is enough to be a fault; only
    # well-formed ``{"code": int}`` entries yield codes (issue #171)
    asyncio.run(
        hub.on_error_list(
            json.dumps({"error_list": [{"code": 3}, {"code": 7}, "weird", {}]})
        )
    )
    assert hub.has_active_error is True
    assert hub.active_error_codes == [3, 7]
    # clearing the list drops the fault again
    asyncio.run(hub.on_error_list(json.dumps({"error_list": []})))
    assert hub.has_active_error is False
    assert hub.active_error_codes == []
    # the dp_107 has_error flag alone still counts, with an empty error list
    _feed_dp107(
        hub,
        mission="MISSION_GLOBAL_CLEAN",
        state="MISSION_STATE_RUNNING",
        has_error=True,
    )
    assert hub.has_active_error is True
    assert hub.active_error_codes == []


def test_dp116_error_notifies_listeners_and_faults_the_mower() -> None:
    probe = _Activity()
    assert (
        probe.feed(mission="MISSION_GLOBAL_CLEAN", state="MISSION_STATE_RUNNING")
        is LawnMowerActivity.MOWING
    )
    # A fault reported only via dp_116 (has_error false) must notify listeners
    # and drive the mower to ERROR the moment it arrives (issue #171).
    listener = MagicMock()
    probe.hub.register_state_listener(listener)
    asyncio.run(probe.hub.on_error_list(json.dumps({"error_list": [{"code": 5}]})))
    listener.assert_called_once()
    probe.entity.update_activity_from_state()
    assert probe.entity.activity is LawnMowerActivity.ERROR
    # An unchanged error list does not re-notify.
    listener.reset_mock()
    asyncio.run(probe.hub.on_error_list(json.dumps({"error_list": [{"code": 5}]})))
    listener.assert_not_called()
    # Clearing the list recovers the mower.
    asyncio.run(probe.hub.on_error_list(json.dumps({"error_list": []})))
    probe.entity.update_activity_from_state()
    assert probe.entity.activity is LawnMowerActivity.MOWING


def test_connection_loss_is_unavailable_not_error_and_recovers() -> None:
    probe = _Activity()
    assert probe.feed(
        mission="MISSION_GLOBAL_CLEAN", state="MISSION_STATE_RUNNING"
    ) is (LawnMowerActivity.MOWING)
    assert probe.entity.available is True

    # Unreachable (asleep, powered off for winter): no fault of the robot.
    probe.hub._set_connection_error(True)
    probe.entity.update_activity_from_state()
    assert probe.entity.available is False
    assert probe.entity.activity is not LawnMowerActivity.ERROR

    probe.hub._set_connection_error(False)
    probe.entity.update_activity_from_state()
    assert probe.entity.available is True
    assert probe.entity.activity is LawnMowerActivity.MOWING


def test_device_fault_stays_error_across_connection_loss() -> None:
    probe = _Activity()
    activity = probe.feed(
        mission="MISSION_GLOBAL_CLEAN",
        state="MISSION_STATE_RUNNING",
        has_error=True,
    )
    assert activity is LawnMowerActivity.ERROR
    assert probe.entity.available is True

    probe.hub._set_connection_error(True)
    assert probe.entity.available is False

    # Back online with the fault still reported: ERROR again.
    probe.hub._set_connection_error(False)
    probe.entity.update_activity_from_state()
    assert probe.entity.available is True
    assert probe.entity.activity is LawnMowerActivity.ERROR


def test_connection_error_makes_every_entity_unavailable() -> None:
    """All entities, the mower included, go unavailable on connection loss."""
    from custom_components.terramow.sensor import SENSORS, TerraMowSensor

    probe = _Activity()
    description = next(d for d in SENSORS if d.key == "battery_state")
    sensor = TerraMowSensor(probe.hub.basic_data, probe.hub.hass, description)
    assert sensor.available is True
    assert probe.entity.available is True

    probe.hub._set_connection_error(True)
    assert sensor.available is False
    assert probe.entity.available is False

    probe.hub._set_connection_error(False)
    assert sensor.available is True
    assert probe.entity.available is True
