"""Live map feed for the map card: the ``terramow/map/subscribe`` command.

One ``MapFeed`` per mower is shared by every open card. It listens to the
mower only while at least one card is subscribed, builds the scene in the
executor, and sends the whole scene once and then only what changed. All
subscribers receive the same events in the same order, so the last state the
feed has sent is the state every card holds.

Events, see docs/en/developers/map_card.md:

- ``scene``: the full map, including the path
- ``path_append``: points to add to the end of the path
- ``path``: a new path that replaces the old one
- ``robot``: the pose to display, or ``None``
- ``closed``: the config entry was unloaded; subscribe again later
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN
from .map_scene import (
    _coerce_angle_radians,
    _split_path_segments,
    build_scene,
    charger_connected,
    display_robot_state,
)

if TYPE_CHECKING:
    from . import TerraMowBasicData

_LOGGER = logging.getLogger(__name__)

WS_SUBSCRIBE_MAP = "terramow/map/subscribe"
BATTERY_STATUS_DP = 108

# One mowing update touches the map and the path; collect them into one build.
SCENE_DEBOUNCE_SECONDS = 0.2

type Point = tuple[float, float]
# A path entry is a point, or None where the pen lifts between two runs.
type Path = list[list[int] | None]


def _point(point: Point) -> list[int]:
    return [round(point[0]), round(point[1])]


def _line(points: list[Point]) -> list[list[int]]:
    return [_point(point) for point in points]


def build_path(points: list[dict[str, Any]]) -> Path:
    """Flatten the mowing runs of a path into one list, separated by None.

    Only mowed stretches are kept, split the same way the map camera splits
    them. A single flat list lets a growing path be sent as its new tail.
    """
    path: Path = []
    for point_type, segment in _split_path_segments(points):
        if point_type != "PATH_POINT_TYPE_CLEANING":
            continue
        if path:
            path.append(None)
        path.extend(_point((point["x"], point["y"])) for point in segment)
    return path


def build_card_scene(
    map_data: dict[str, Any], path_data: dict[str, Any]
) -> tuple[dict[str, Any], Path]:
    """Build the JSON scene and the path for the card, in map coordinates."""
    scene = build_scene(map_data, path_data, {})
    station = scene["station_pose"]
    return {
        "map_id": map_data.get("id"),
        "name": map_data.get("name"),
        "resolution": map_data.get("resolution"),
        "extent": _line(scene["map_extent"]),
        "station": None
        if station is None
        else {
            "x": round(station["x"]),
            "y": round(station["y"]),
            "yaw": _coerce_angle_radians(station["theta"], milli_radian=True),
        },
        "regions": [
            {
                "id": region["id"],
                "name": region["name"],
                "boundary": _line(region["boundary"]),
                "zones": [
                    {
                        "id": zone["id"],
                        "name": zone["name"],
                        "boundary": _line(zone["boundary"]),
                        "holes": [_line(hole) for hole in zone["inner_boundaries"]],
                        "center": _point(zone["center"]) if zone["center"] else None,
                    }
                    for zone in region["sub_regions"]
                ],
            }
            for region in scene["regions"]
        ],
        "forbidden_zones": [
            _line(zone)
            for key in ("forbidden_zones", "physical_forbidden_zones")
            for zone in scene[key]
        ],
        "virtual_walls": [_line(wall) for wall in scene["virtual_walls"]],
    }, build_path(scene["current_path_points"])


def _map_event(
    old: tuple[dict[str, Any], Path] | None, new: tuple[dict[str, Any], Path]
) -> dict[str, Any] | None:
    """The smallest event that turns the old state into the new one."""
    scene, path = new
    if old is None or old[0] != scene:
        return {"type": "scene", "scene": scene, "path": path}
    old_path = old[1]
    if path == old_path:
        return None
    if path[: len(old_path)] == old_path:
        return {"type": "path_append", "points": path[len(old_path) :]}
    return {"type": "path", "path": path}


@dataclass(eq=False)
class _Subscriber:
    """One card's WebSocket subscription."""

    connection: websocket_api.ActiveConnection
    msg_id: int

    def send(self, event: dict[str, Any]) -> None:
        self.connection.send_message(websocket_api.event_message(self.msg_id, event))


class MapFeed:
    """Mower updates in, WebSocket events to every subscribed card out."""

    def __init__(self, hass: HomeAssistant, basic_data: TerraMowBasicData) -> None:
        self._hass = hass
        self._basic_data = basic_data
        self._mower = basic_data.lawn_mower
        self._subscribers: set[_Subscriber] = set()
        self._unsubscribers: list[Callable[[], None]] = []
        self._timer: asyncio.TimerHandle | None = None
        self._build_task: asyncio.Task[None] | None = None
        self._dirty = False
        # What every subscriber currently shows.
        self._state: tuple[dict[str, Any], Path] | None = None
        self._robot: dict[str, Any] | None = None

    @callback
    def subscribe(
        self, connection: websocket_api.ActiveConnection, msg_id: int
    ) -> Callable[[], None]:
        """Add a card, send it the current state and return its unsubscribe."""
        subscriber = _Subscriber(connection, msg_id)
        if not self._subscribers:
            self._start()
        # Pose first: a fast first build may already be done here, and the order
        # must not depend on that.
        subscriber.send({"type": "robot", "robot": self._robot})
        if self._state is not None:
            scene, path = self._state
            subscriber.send({"type": "scene", "scene": scene, "path": path})
        self._subscribers.add(subscriber)

        @callback
        def unsubscribe() -> None:
            self._subscribers.discard(subscriber)
            if not self._subscribers:
                self.stop()

        return unsubscribe

    @callback
    def _start(self) -> None:
        mower = self._mower
        self._robot = self._current_robot()
        self._unsubscribers = [
            mower.register_map_callback(self._on_scene_source),
            mower.register_path_callback(self._on_scene_source),
            mower.register_pose_callback(self._on_robot_source),
            mower.register_callback(BATTERY_STATUS_DP, self._on_robot_source),
        ]
        self._start_build()

    @callback
    def stop(self) -> None:
        """Stop listening and drop any build that is still running."""
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers.clear()
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._build_task is not None:
            self._build_task.cancel()
            self._build_task = None
        self._subscribers.clear()
        if self._basic_data.map_feed is self:
            self._basic_data.map_feed = None

    @callback
    def close(self) -> None:
        """Tell the cards that the mower is being unloaded, then stop."""
        self._broadcast({"type": "closed"})
        self.stop()

    @callback
    def _broadcast(self, event: dict[str, Any]) -> None:
        for subscriber in tuple(self._subscribers):
            subscriber.send(event)

    # The mower schedules callbacks as tasks, so one can still arrive after
    # stop(); without subscribers it must not start anything again.
    async def _on_scene_source(self, _data: Any) -> None:
        if self._subscribers and self._timer is None:
            self._timer = self._hass.loop.call_later(
                SCENE_DEBOUNCE_SECONDS, self._start_build
            )

    async def _on_robot_source(self, _data: Any) -> None:
        if self._subscribers:
            self._update_robot()

    @callback
    def _start_build(self) -> None:
        self._timer = None
        self._dirty = True
        # A build without a map finishes before the call below returns.
        if self._build_task is None or self._build_task.done():
            self._build_task = self._hass.async_create_background_task(
                self._async_build(), f"{DOMAIN} map feed"
            )

    async def _async_build(self) -> None:
        """Build until no newer data arrived; one build runs at a time."""
        while self._dirty:
            self._dirty = False
            # Until a map arrives there is nothing to draw.
            if not (map_data := self._mower.map_data):
                continue
            try:
                state, event = await self._hass.async_add_executor_job(
                    self._build, map_data, self._mower.path_data, self._state
                )
            except Exception:
                _LOGGER.exception("Failed to build the map card scene")
                continue
            self._state = state
            if event is not None:
                self._broadcast(event)
            # The docked pose comes from the map's station.
            self._update_robot()

    @staticmethod
    def _build(
        map_data: dict[str, Any],
        path_data: dict[str, Any],
        old: tuple[dict[str, Any], Path] | None,
    ) -> tuple[tuple[dict[str, Any], Path], dict[str, Any] | None]:
        new = build_card_scene(map_data, path_data)
        return new, _map_event(old, new)

    def _current_robot(self) -> dict[str, Any] | None:
        mower = self._mower
        state = display_robot_state(
            mower.pose, mower.map_data or {}, charger_connected(mower.battery_status)
        )
        pose: dict[str, Any] | None = state["display_pose"]
        return None if pose is None else {**pose, "source": state["source"]}

    @callback
    def _update_robot(self) -> None:
        """Send the pose if it changed; a docked mower repeats the same one."""
        robot = self._current_robot()
        if robot != self._robot:
            self._robot = robot
            self._broadcast({"type": "robot", "robot": robot})


@callback
def async_setup_map_feed(hass: HomeAssistant) -> None:
    """Register the WebSocket command."""
    websocket_api.async_register_command(hass, ws_subscribe_map)


@callback
def async_stop_map_feed(basic_data: TerraMowBasicData) -> None:
    """Close the feed of a mower that is being unloaded."""
    if basic_data.map_feed is not None:
        basic_data.map_feed.close()


@websocket_api.websocket_command(
    {
        vol.Required("type"): WS_SUBSCRIBE_MAP,
        vol.Required("entity_id"): cv.entity_domain("lawn_mower"),
    }
)
@callback
def ws_subscribe_map(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Subscribe a card to the live map of one lawn mower entity."""
    entity_id = msg["entity_id"]
    if not connection.user.permissions.check_entity(entity_id, POLICY_READ):
        raise Unauthorized(entity_id=entity_id, permission=POLICY_READ)
    for basic_data in hass.data.get(DOMAIN, {}).values():
        mower = basic_data.lawn_mower
        if mower is not None and mower.entity_id == entity_id:
            break
    else:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, f"No TerraMow mower {entity_id}"
        )
        return
    if basic_data.map_feed is None:
        basic_data.map_feed = MapFeed(hass, basic_data)
    connection.send_result(msg["id"])
    connection.subscriptions[msg["id"]] = basic_data.map_feed.subscribe(
        connection, msg["id"]
    )
