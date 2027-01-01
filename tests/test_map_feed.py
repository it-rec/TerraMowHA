"""terramow/map/subscribe: one shared live map feed per mower."""

import asyncio
import math
from copy import deepcopy
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.terramow import TerraMowBasicData, async_unload_entry, map_feed
from custom_components.terramow.const import DOMAIN
from custom_components.terramow.lawn_mower import TerraMowLawnMowerEntity
from custom_components.terramow.map_feed import build_card_scene, build_path

ENTITY_ID = "lawn_mower.terramow"
CLEANING = "PATH_POINT_TYPE_CLEANING"
MOVE = "PATH_POINT_TYPE_MOVE"
RESUME = "PATH_POINT_TYPE_RESUME"


def _polygon(*points: tuple[float, float]) -> dict:
    return {"points": [{"x": x, "y": y} for x, y in points]}


MAP_DATA = {
    "id": 1,
    "name": "Garden",
    "width": 100,
    "height": 80,
    "resolution": 50,
    "origin": {"x": 0, "y": 0},
    "station_pose": {"x": 1200, "y": 3400, "theta": 1500},
    "regions": [
        {
            "id": 100,
            "name": "Main",
            "boundary": _polygon((0, 0), (5000, 0), (5000, 4000)),
            "sub_regions": [
                {
                    "id": 7,
                    "name": "Front",
                    "boundary": _polygon((0, 0), (2000.4, 0), (2000, 1999.6)),
                    "inner_boundarys": [_polygon((10, 10), (20, 10), (20, 20))],
                    "center": {"x": 1000, "y": 500},
                },
                {"id": 8},
            ],
        }
    ],
    "forbidden_zones": [{"polygon": _polygon((1, 1), (2, 1), (2, 2))}],
    "physical_forbidden_zones": [{"polygon": _polygon((3, 3), (4, 3), (4, 4))}],
    "virtual_walls": [{"line": _polygon((5, 5), (9, 5))}],
}


def _path(*points: tuple[float, float, str], map_id: int = 1) -> dict:
    return {
        "id": 5,
        "map_id": map_id,
        "points": [
            {"position": {"x": x, "y": y}, "type": kind} for x, y, kind in points
        ],
    }


@pytest.fixture(autouse=True)
def no_debounce():
    with patch.object(map_feed, "SCENE_DEBOUNCE_SECONDS", 0):
        yield


@pytest.fixture
async def mower(hass: HomeAssistant) -> TerraMowLawnMowerEntity:
    assert await async_setup_component(hass, DOMAIN, {})
    basic_data = TerraMowBasicData("192.0.2.91", "")
    entity = TerraMowLawnMowerEntity(basic_data, hass)
    entity.entity_id = ENTITY_ID
    entity._map_data = deepcopy(MAP_DATA)
    entity._path_data = _path((0, 0, CLEANING), (10, 0, CLEANING))
    hass.data.setdefault(DOMAIN, {})["entry"] = basic_data
    return entity


async def _subscribe(client, entity_id: str = ENTITY_ID) -> dict:
    await client.send_json_auto_id(
        {"type": "terramow/map/subscribe", "entity_id": entity_id}
    )
    return await client.receive_json()


async def _event(client) -> dict:
    message = await asyncio.wait_for(client.receive_json(), 5)
    assert message["type"] == "event"
    return message["event"]


async def _push_path(mower: TerraMowLawnMowerEntity, path: dict) -> None:
    mower._path_data = path
    for callback in tuple(mower.path_callbacks):
        await callback(path)


async def _push_map(mower: TerraMowLawnMowerEntity, map_data: dict) -> None:
    mower._map_data = map_data
    for callback in tuple(mower.map_callbacks):
        await callback(map_data)


async def _push_pose(mower: TerraMowLawnMowerEntity, pose: dict) -> None:
    mower._pose = pose
    for callback in tuple(mower.pose_callbacks):
        await callback(pose)


async def _no_event(hass: HomeAssistant, client) -> None:
    """A ping answered next proves that no event was queued before it."""
    await asyncio.sleep(0.02)
    await hass.async_block_till_done(wait_background_tasks=True)
    await client.send_json_auto_id({"type": "ping"})
    assert (await client.receive_json())["type"] == "pong"


def test_scene_contains_the_map_in_whole_millimetres() -> None:
    scene, path = build_card_scene(
        MAP_DATA, _path((0, 0, CLEANING), (9.6, 0, CLEANING))
    )
    assert scene == {
        "map_id": 1,
        "name": "Garden",
        "resolution": 50,
        "extent": [[0, 0], [5000, 0], [5000, 4000], [0, 4000]],
        "station": {"x": 1200, "y": 3400, "yaw": 1.5},
        "regions": [
            {
                "id": 100,
                "name": "Main",
                "boundary": [[0, 0], [5000, 0], [5000, 4000]],
                "zones": [
                    {
                        "id": 7,
                        "name": "Front",
                        "boundary": [[0, 0], [2000, 0], [2000, 2000]],
                        "holes": [[[10, 10], [20, 10], [20, 20]]],
                        "center": [1000, 500],
                    },
                    {
                        "id": 8,
                        "name": None,
                        "boundary": [],
                        "holes": [],
                        "center": None,
                    },
                ],
            }
        ],
        "forbidden_zones": [[[1, 1], [2, 1], [2, 2]], [[3, 3], [4, 3], [4, 4]]],
        "virtual_walls": [[[5, 5], [9, 5]]],
    }
    assert path == [[0, 0], [10, 0]]


def test_scene_tolerates_a_map_without_geometry() -> None:
    scene, path = build_card_scene({"id": 3}, {})
    assert scene["map_id"] == 3
    assert scene["station"] is None
    assert scene["regions"] == []
    assert path == []


def test_path_of_another_map_is_not_drawn() -> None:
    _, path = build_card_scene(
        MAP_DATA, _path((0, 0, CLEANING), (1, 1, CLEANING), map_id=2)
    )
    assert path == []


def test_path_lifts_the_pen_between_mowing_runs() -> None:
    points = [
        {"x": x, "y": 0, "type": kind}
        for x, kind in enumerate(
            (CLEANING, CLEANING, MOVE, MOVE, CLEANING, RESUME, CLEANING, CLEANING)
        )
    ]
    assert build_path(points) == [
        [0, 0],
        [1, 0],
        None,
        [3, 0],  # a run starts where the transfer ended, as in the camera
        [4, 0],
        None,
        [6, 0],
        [7, 0],
    ]


async def test_subscription_sends_the_scene_then_only_changes(
    hass: HomeAssistant, mower, hass_ws_client
) -> None:
    client = await hass_ws_client(hass)
    assert (await _subscribe(client))["success"]
    assert await _event(client) == {"type": "robot", "robot": None}
    event = await _event(client)
    assert event["type"] == "scene"
    assert event["scene"]["map_id"] == 1
    assert event["path"] == [[0, 0], [10, 0]]

    start = ((0, 0, CLEANING), (10, 0, CLEANING))
    await _push_path(mower, _path(*start, (20, 0, CLEANING)))
    assert await _event(client) == {"type": "path_append", "points": [[20, 0]]}

    # The same data again is not worth an event.
    await _push_path(mower, _path(*start, (20, 0, CLEANING)))
    await _no_event(hass, client)

    # A new session starts over.
    await _push_path(mower, _path((5, 5, CLEANING)))
    assert await _event(client) == {"type": "path", "path": [[5, 5]]}

    await _push_map(mower, {**MAP_DATA, "name": "Renamed"})
    event = await _event(client)
    assert event["type"] == "scene"
    assert event["scene"]["name"] == "Renamed"


async def test_cards_share_one_feed_and_late_ones_get_the_current_state(
    hass: HomeAssistant, mower, hass_ws_client
) -> None:
    first = await hass_ws_client(hass)
    await _subscribe(first)
    await _event(first)
    await _event(first)

    with patch.object(map_feed, "build_card_scene", wraps=build_card_scene) as build:
        second = await hass_ws_client(hass)
        await _subscribe(second)
        assert (await _event(second))["type"] == "robot"
        assert (await _event(second))["type"] == "scene"
        build.assert_not_called()

        await _push_path(
            mower, _path((0, 0, CLEANING), (10, 0, CLEANING), (20, 0, CLEANING))
        )
        expected = {"type": "path_append", "points": [[20, 0]]}
        assert await _event(first) == expected
        assert await _event(second) == expected
        build.assert_called_once()


async def test_updates_during_a_build_are_sent_afterwards(
    hass: HomeAssistant, mower, hass_ws_client
) -> None:
    newer = _path((0, 0, CLEANING), (10, 0, CLEANING), (20, 0, CLEANING))

    def build_while_data_arrives(map_data, path_data):
        if path_data is not newer:
            mower._path_data = newer
            hass.loop.call_soon_threadsafe(mower.basic_data.map_feed._start_build)
        return build_card_scene(map_data, path_data)

    with patch.object(map_feed, "build_card_scene", build_while_data_arrives):
        client = await hass_ws_client(hass)
        await _subscribe(client)
        await _event(client)
        assert (await _event(client))["path"] == [[0, 0], [10, 0]]
        assert await _event(client) == {"type": "path_append", "points": [[20, 0]]}


async def test_a_failed_build_does_not_end_the_feed(
    hass: HomeAssistant, mower, hass_ws_client, caplog
) -> None:
    client = await hass_ws_client(hass)
    with patch.object(map_feed, "build_card_scene", side_effect=ValueError("bad map")):
        await _subscribe(client)
        await _event(client)
        await _no_event(hass, client)
    assert "Failed to build the map card scene" in caplog.text

    await _push_map(mower, mower.map_data)
    assert (await _event(client))["type"] == "scene"


async def test_scene_waits_for_the_first_map(
    hass: HomeAssistant, mower, hass_ws_client
) -> None:
    mower._map_data = {}
    client = await hass_ws_client(hass)
    await _subscribe(client)
    assert (await _event(client))["type"] == "robot"
    await _no_event(hass, client)

    await _push_map(mower, deepcopy(MAP_DATA))
    assert (await _event(client))["type"] == "scene"


async def test_robot_pose_is_live_or_docked(
    hass: HomeAssistant, mower, hass_ws_client
) -> None:
    mower._pose = {"x": 1, "y": 2, "yaw": 0.5}
    client = await hass_ws_client(hass)
    await _subscribe(client)
    assert (await _event(client))["robot"] == {
        "x": 1,
        "y": 2,
        "yaw": 0.5,
        "source": "live_pose",
    }
    await _event(client)

    await _push_pose(mower, {"x": 1, "y": 2, "yaw": 0.5, "timestamp_ms": 9})
    await _no_event(hass, client)

    # An all-zero pose is invalid; on the charger the mower is at the station.
    mower._battery_status = {"charger_connected": True}
    await _push_pose(mower, {"x": 0, "y": 0, "yaw": 0})
    robot = (await _event(client))["robot"]
    assert (robot["x"], robot["y"], robot["source"]) == (1200, 3400, "dock_fallback")
    assert robot["yaw"] == pytest.approx(1.5 - math.pi)


async def test_last_unsubscribe_releases_the_mower(
    hass: HomeAssistant, mower, hass_ws_client
) -> None:
    client = await hass_ws_client(hass)
    subscription = (await _subscribe(client))["id"]
    await _event(client)
    await _event(client)
    feed = mower.basic_data.map_feed
    assert mower.path_callbacks
    with patch.object(map_feed, "SCENE_DEBOUNCE_SECONDS", 60):
        await _push_path(mower, _path((1, 1, CLEANING)))
    assert feed._timer is not None

    await client.send_json_auto_id(
        {"type": "unsubscribe_events", "subscription": subscription}
    )
    while (await client.receive_json())["type"] != "result":
        pass
    assert mower.basic_data.map_feed is None
    assert not mower.map_callbacks
    assert not mower.path_callbacks
    assert not mower.pose_callbacks
    assert 108 not in mower.callbacks

    # Callbacks that were already queued must not revive the feed.
    await feed._on_scene_source(None)
    await feed._on_robot_source(None)
    assert feed._timer is None
    assert feed._build_task is None


async def test_unload_closes_the_feed(
    hass: HomeAssistant, registered_mower, hass_ws_client
) -> None:
    assert await async_setup_component(hass, DOMAIN, {})
    entry, mower = await registered_mower()
    mower.entity_id = ENTITY_ID
    client = await hass_ws_client(hass)
    await _subscribe(client)
    await _event(client)

    with patch.object(hass.config_entries, "async_unload_platforms", return_value=True):
        assert await async_unload_entry(hass, entry)
    assert await _event(client) == {"type": "closed"}
    assert not mower.path_callbacks
    assert (await _subscribe(client))["error"]["code"] == "not_found"


async def test_subscription_needs_read_permission(
    hass: HomeAssistant, mower, hass_ws_client, hass_admin_user
) -> None:
    hass_admin_user.mock_policy({})
    client = await hass_ws_client(hass)
    assert (await _subscribe(client))["error"]["code"] == "unauthorized"
    assert mower.basic_data.map_feed is None


@pytest.mark.parametrize(
    ("entity_id", "code"),
    [("lawn_mower.other", "not_found"), ("sensor.terramow", "invalid_format")],
)
async def test_unknown_entities_are_rejected(
    hass: HomeAssistant, mower, hass_ws_client, entity_id, code
) -> None:
    client = await hass_ws_client(hass)
    assert (await _subscribe(client, entity_id))["error"]["code"] == code
