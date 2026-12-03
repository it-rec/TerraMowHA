"""Device hub for the TerraMow integration.

The hub owns everything protocol- and state-related: the MQTT connection
(an asyncio task around ``aiomqtt``), the data point caches, the map/path
HTTP fetching and the command helpers. Entities consume it through
``basic_data.lawn_mower`` (the attribute keeps its historical name so the
entity-facing API is unchanged) and register callbacks for push updates.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import gzip
import json
import logging
import math
import os
import random
import re
import threading
import time
from collections import Counter, OrderedDict, deque
from collections.abc import Callable
from datetime import timedelta
from enum import Enum
from functools import partial
from typing import TYPE_CHECKING, Any, cast

import aiohttp
import aiomqtt
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .battery_health import BatteryHealthTracker
from .const import (
    APP_DP_TOPIC_FILTER,
    COMMAND_ACK_DP,
    COMMAND_ACK_TIMEOUT,
    COMMAND_REPLY_DPS,
    COMMAND_REPLY_TIMEOUT,
    COMPATIBILITY_INFO_DP,
    CONF_SERIAL,
    DOMAIN,
    MAP_EDIT_CODE_MAP_NOT_SENT,
    MAP_EDIT_DP,
    MAP_INFO_TOPIC,
    MAP_META_TOPIC,
    MIN_EDGE_TRIM_CONTROL_VERSION,
    MODEL_NAME_TOPIC,
    MQTT_PORT,
    MQTT_RECONNECT_BASE_DELAY,
    MQTT_RECONNECT_MAX_DELAY,
    MQTT_USERNAME,
    PATH_HISTORY_META_TOPIC,
    PATH_META_TOPIC,
    POSE_TOPIC,
    SCHEDULE_CMD_ADD,
    SCHEDULE_CMD_DELETE,
    SCHEDULE_CMD_GET,
    SCHEDULE_CMD_MODIFY,
    SCHEDULE_CMD_SET_DISABLED_WEEK_DAYS,
    SCHEDULE_CMD_SET_GLOBAL_DISABLED,
    SCHEDULE_DP,
    SCHEDULE_MODE_TIME_SLOT,
    SCHEDULE_REFRESH_CMDS,
    SCHEDULE_TYPE_GLOBAL_V2,
    WEEKDAY_TO_DEVICE,
    ZONE_PRESENCE_SAMPLE_SECONDS,
    CompatibilityStatus,
)
from .entity_utils import async_get_entry_device
from .issues import (
    async_sync_base_station_maintenance_issue,
    async_sync_blade_maintenance_issue,
    async_sync_compatibility_issue,
)
from .map_integrity import (
    changed_geometry_layers,
    geometry_digest,
    snapshot_map_geometry,
)
from .map_safety import evaluate_pose, pose_point, segment_is_observable
from .map_scene import (
    extract_cleaning_path_runs,
    point_in_polygon,
    simplify_path_pixels,
)
from .mission_preflight import MissionPreflightTracker, zone_geometry_signature
from .passage_reliability import PassageReliabilityTracker
from .zone_planner import build_zone_plan

if TYPE_CHECKING:
    from . import TerraMowBasicData

_LOGGER = logging.getLogger(__name__)

# A control command ready to publish: (data point id, payload with seq).
PlannedCommand = tuple[int, dict[str, Any]]

# Define the regular expression pattern
TOPIC_PATTERN = re.compile(r"^data_point/(\d+)/robot$")
APP_TOPIC_PATTERN = re.compile(r"^data_point/(\d+)/app$")

# How many *changes* to remember per undocumented data point. Bounded so the
# diagnostics export stays small; only value changes are recorded (see
# ``on_mqtt_message``), so this is a window of transitions, not raw messages.
UNKNOWN_DP_HISTORY_MAXLEN = 30

# Persistent JSONL trace of undocumented-dp *changes*, written to the HA config
# dir only while debug logging is enabled. Unlike the in-memory history above it
# survives restarts, so slow-moving undocumented dps can be decoded over days.
# Rotated once at the size cap so it cannot grow without bound.
UNKNOWN_DP_LOG_FILE = "terramow_unknown_dp.jsonl"
UNKNOWN_DP_LOG_MAX_BYTES = 5 * 1024 * 1024

# The firmware keeps reporting ``state=RUNNING`` / ``sub_mission=SAVING_MAP``
# after it has docked and finished uploading the map, and never clears it on
# its own — the stale state sticks until the next mow (issue #142). Once the
# save has been running this long without the upload reaching 100 %, the
# displayed sub-mission / state decay back to idle anyway, so a missed or
# stalled progress signal can't leave the mower looking busy for hours.
MAP_SAVE_DISPLAY_TIMEOUT = 30 * 60  # seconds

# The firmware resets ``mission`` to IDLE the moment the mower docks, even when
# the lawn isn't finished, with no dp_107 signal separating a pause (e.g.
# returned because sunlight was gone, will resume) from a genuine completion
# (follow-up to issue #142). The session-level "active job" view keeps reporting
# the active mow mission for at most this long after the device idles, then
# falls back to idle so a cancelled or parked session can't linger indefinitely
# the way the stale sub-mission/state did before #142.
ACTIVE_MISSION_DISPLAY_TIMEOUT = 6 * 60 * 60  # seconds

# A firmware install ends with the mower rebooting, which takes its MQTT broker
# down for a minute or two. Field capture (issue #208, S1200 9.9.32 -> 9.9.43):
# dp_107 ``is_upgrading`` went true at 21:17:54, the broker dropped at 21:24:41
# and was back on the new version at 21:26:02. A connection loss while the
# device's last report says it is upgrading is that expected reboot, not a
# fault, for at most this long after the upgrade was announced. Past it, a
# still-missing mower is reported as an error again (a failed install).
FIRMWARE_UPGRADE_REBOOT_GRACE = 30 * 60  # seconds

# The firmware also clears the realtime path whenever the mower docks —
# including a mid-session recharge — so everything mowed before the dock
# vanished from the map until the session's next path push (issue #214). The
# hub archives the outgoing track as a finished segment instead and keeps it
# until the session completes/aborts, a new session starts, or the map
# changes. Archived segments are RDP-simplified (millimetre tolerances) and
# capped so a firmware resetting the path pathologically often cannot grow
# memory without bound.
SESSION_PATH_SIMPLIFY_EPSILON_MM = 25.0
SESSION_PATH_SIMPLIFY_MIN_SEGMENT_MM = 40.0
# Since the archive splits a track into one segment per *mowing run* (#263), a
# segment count says nothing about how much lawn is remembered: a lawn mowed in
# stripes yields one run per stripe, so a few hundred segments can be a single
# leg. Capping the count therefore threw away the earliest-mowed ground in the
# middle of a job (issue #326). The archives are budgeted by total point count
# instead, and an over-budget list is compacted by re-simplifying its oldest
# segments with a coarser tolerance — a track drawn from fewer vertices still
# follows the same ground, while dropping a segment erases a patch the mower
# really did mow.
MAX_SESSION_PATH_POINTS = 20000
MIN_SESSION_PATH_SEGMENT_POINTS = 8
# Hard ceiling on how far compaction may move a drawn track away from the
# ground the mower actually covered. RDP guarantees every vertex it keeps stays
# within the tolerance of the original polyline, so a ceiling well below the
# mow spacing means a compacted track can never bridge a strip it did not mow.
#
# Without a ceiling the tolerance simply doubled until the shape was gone, and
# because compaction re-simplifies already-simplified points the error
# compounds pass over pass. On a saturated archive that ground *every* segment
# down to its point floor: a real store held 2277 segments of 8 points each,
# spanning 7 m on average, drawn as straight lines across the lawn and across
# gaps the mower never crossed (issue #332). Eight points over seven metres is
# not a track any more. Past this ceiling the honest move is to drop the oldest
# tracks whole — losing the earliest ground is visible and true, a straight
# line through unmowed lawn is neither.
SESSION_PATH_MAX_SIMPLIFY_MM = 200.0

# The archived segments are also persisted to disk (issue #239): a Home
# Assistant restart mid-job — e.g. installing an integration update while the
# mower waits out rain or recharges — used to drop everything mowed before the
# restart, because the device only re-serves the *current* leg's path. On
# startup the stored segments are parked until the first dp_113 frame shows
# whether the session is still open (non-zero counters, not completed); a
# finished or new session discards them. Writes are debounced.
SESSION_PATH_STORE_VERSION = 1
SESSION_PATH_SAVE_DELAY = 10.0  # seconds

# Cycle-level "already mowed" coverage (issue #202, approach B): the firmware
# does not expose its bird-view raster locally (probe 2026-07-21), so the hub
# accumulates its own coverage from the mow tracks — across sessions, until
# the cycle ends. App-parity clearing: a manual "end job / clear progress"
# clears it immediately; a completed cycle keeps it visible until the next
# session starts; a map switch always clears. Persisted in the same store.
#
# What marks "the next session" is the device's dp_113 counters restarting at
# zero, not the completion flag. The firmware reports MISSION_STATE_COMPLETE
# when it docks for the night on an unfinished lawn and then resumes the same
# job the next morning, and it sometimes omits the flag when a job really did
# end — so the flag alone both wiped a resumed job's earlier coverage and left
# a finished job's coverage shading the next one (issue #214). The counters
# keep their final value after a job ends and only restart when the device
# begins a new one, which makes them the reliable boundary.
# The coverage layer draws as a wide (~320 mm) swath, so its polylines need far
# less point detail than the thin session-path lines. Simplifying coverage
# segments coarsely and capping their point count keeps the persisted store
# small (it was reaching several MB — needless flash writes on the USB SSD and
# a slow load) and the per-frame swath draw cheap, with no visible change.
COVERAGE_SIMPLIFY_EPSILON_MM = 90.0
COVERAGE_MAX_POINTS_PER_SEGMENT = 48
# Point budget for the cycle coverage, compacted the same way as the session
# archive above (issue #326). Coarser than the session budget: the swath is
# wide, so a coverage segment thinned to a handful of vertices still shades the
# same patch of lawn.
MAX_COVERAGE_POINTS = 16000
MIN_COVERAGE_SEGMENT_POINTS = 4
# Same fidelity ceiling as the session archive, one notch coarser: the coverage
# swath is ~320 mm wide, so a little more slack still shades the same lawn.
COVERAGE_MAX_SIMPLIFY_MM = 300.0


def _thin_points(points: list[dict[str, Any]], target: int) -> list[dict[str, Any]]:
    """Evenly thin a polyline to ``target`` points, keeping both endpoints.

    Keeping the endpoints matters: the thinned track must still span the whole
    run it was built from, or the drawn swath would stop short of where the
    mower actually reached.
    """
    if target >= len(points) or target < 2:
        return points
    step = (len(points) - 1) / (target - 1)
    return [points[round(i * step)] for i in range(target)]


def _shrink_segment(
    points: list[dict[str, Any]],
    target: int,
    epsilon: float,
    max_epsilon: float,
) -> list[dict[str, Any]]:
    """Reduce a polyline toward ``target`` points without cutting corners.

    Re-simplifies with a coarsening tolerance: RDP removes the vertices whose
    removal moves the drawn line least, so a shrunken track still follows the
    lawn the mower drove. Thinning by index instead drops corner vertices and
    bridges them with diagonals the mower never drove — the ghost lines of
    issue #332 — so it is kept only as the fallback for malformed points that
    carry no coordinates.

    The tolerance never grows past ``max_epsilon``, which is what keeps the
    drawn track honest: RDP holds every kept vertex within the tolerance of
    the original line, so the ceiling is a hard bound on how far compaction
    may move the track. Returning more than ``target`` points is therefore the
    expected outcome on a shape that genuinely needs them — the caller then
    drops the oldest tracks whole rather than flattening every one of them.
    """
    if target >= len(points) or target < 2:
        return points
    try:
        pairs = [(float(point["x"]), float(point["y"])) for point in points]
    except (KeyError, TypeError, ValueError):
        return _thin_points(points, target)
    # simplify_path_pixels declares int tuples but is value-agnostic; the
    # archives store float millimetres.
    pixels = cast("list[tuple[int, int]]", pairs)
    while len(pixels) > target and epsilon < max_epsilon:
        epsilon = min(epsilon * 2.0, max_epsilon)
        pixels = simplify_path_pixels(pixels, epsilon, 0.0)
    if len(pixels) >= len(points):
        return points
    return [{"x": x, "y": y} for x, y in pixels]


def _archive_health(
    segments: list[list[dict[str, Any]]],
    max_points: int,
    min_points_per_segment: int,
) -> dict[str, Any]:
    """Summarise an archive's shape so a bug report can show it.

    The totals are the least interesting part. What diagnoses a sick archive
    is the *distribution*: a median segment sitting exactly on the point floor
    means compaction has ground every track down as far as it may go, and a
    large gap between consecutive points means a track is being drawn
    straighter than the mower drove it. A real store carried 2277 segments of
    8 points each — the floor — with gaps up to 23 m, and the map showed
    straight lines across the lawn (issue #332).

    None of that was visible in diagnostics at the time; it could only be
    found by reading the store off the device's disk, which is not something
    a bug reporter can be asked to do. Hence this summary. The point
    coordinates themselves stay local — the lawn's geometry is private.
    """
    lengths = sorted(len(segment) for segment in segments)
    gaps: list[float] = []
    for segment in segments:
        for start, end in zip(segment, segment[1:], strict=False):
            try:
                dx = float(end["x"]) - float(start["x"])
                dy = float(end["y"]) - float(start["y"])
            except (KeyError, TypeError, ValueError):
                continue  # malformed point: no distance to measure
            gaps.append(math.hypot(dx, dy))
    gaps.sort()

    def at(values: list[float], fraction: float) -> float | None:
        if not values:
            return None
        return round(values[min(len(values) - 1, int(len(values) * fraction))], 1)

    return {
        "segments": len(segments),
        "points": sum(lengths),
        "budget": max_points,
        "point_floor": min_points_per_segment,
        # The tell-tale: segments compaction can no longer shrink.
        "segments_at_floor": sum(
            1 for length in lengths if length <= min_points_per_segment
        ),
        "points_per_segment": {
            "min": lengths[0] if lengths else None,
            "median": lengths[len(lengths) // 2] if lengths else None,
            "max": lengths[-1] if lengths else None,
        },
        # Distance between consecutive points of a drawn track, in mm. A
        # healthy track is sub-metre; metres mean the shape is gone.
        "point_gap_mm": {
            "median": at(gaps, 0.5),
            "p90": at(gaps, 0.9),
            "p99": at(gaps, 0.99),
            "max": at(gaps, 1.0),
        },
    }


def _compact_segments(
    segments: list[list[dict[str, Any]]],
    max_points: int,
    min_points_per_segment: int,
    epsilon: float,
    max_epsilon: float,
) -> None:
    """Bring an archive list back inside its point budget, in place.

    Shrinks the oldest segments first — they are the ones whose exact shape
    matters least — but never past ``max_epsilon`` of deviation from the track
    the mower actually drove. Once no segment can give up another vertex
    within that ceiling, the oldest segments are dropped whole.

    Losing a whole segment means losing a mowed patch from the map (issue
    #326), so it stays the last resort. It is still the right last resort:
    shrinking everything without a fidelity ceiling turned a saturated archive
    into straight lines across the lawn (issue #332), which is worse than an
    honest gap — the map claimed ground the mower never touched.

    ``min_points_per_segment`` must be at least 2: a track needs both of its
    endpoints to still span the ground it covered.
    """
    total = sum(len(segment) for segment in segments)
    while total > max_points:
        shrunk_any = False
        for index, segment in enumerate(segments):  # oldest first
            if total <= max_points:
                break
            if len(segment) <= min_points_per_segment:
                continue
            target = max(min_points_per_segment, len(segment) // 2)
            shrunk = _shrink_segment(segment, target, epsilon, max_epsilon)
            if len(shrunk) < len(segment):
                segments[index] = shrunk
                total -= len(segment) - len(shrunk)
                shrunk_any = True
        if not shrunk_any:
            break  # no segment can shrink further without redrawing it
    while segments and total > max_points:
        _LOGGER.debug("Archive over budget, fully shrunk: dropping the oldest track")
        total -= len(segments[0])
        del segments[0]


def _slim_coverage_segment(
    run: list[dict[str, Any]],
) -> list[dict[str, Any]] | None:
    """Coarsely simplify + point-cap a mowing run for the wide coverage swath.

    Returns ``None`` when the run collapses to fewer than two points.
    """
    simplified = simplify_path_pixels(
        [(point["x"], point["y"]) for point in run],
        COVERAGE_SIMPLIFY_EPSILON_MM,
        SESSION_PATH_SIMPLIFY_MIN_SEGMENT_MM,
    )
    if len(simplified) < 2:
        return None
    points = [{"x": x, "y": y} for x, y in simplified]
    return _thin_points(points, COVERAGE_MAX_POINTS_PER_SEGMENT)


# How many candidate offsets ``_lost_path_points`` probes before giving up. A
# stalled mower repeats the same position for many points, so an unbounded
# search for where the incoming payload resumes could degrade to O(n²) on a
# long track.
MAX_PATH_WINDOW_PROBES = 32


def _raw_path_point_key(point: dict[str, Any]) -> tuple[Any, Any, str]:
    """Identity key for a raw ha_path_v1 point: rounded position plus type.

    Comparing raw dicts requires bit-identical floats; a firmware re-serving
    the same track through a serializer round-trip must still compare equal,
    so points are matched on their millimetre-scale rounded coordinates.
    """
    position = point.get("position")
    position = position if isinstance(position, dict) else {}
    x_raw = position.get("x")
    y_raw = position.get("y")
    if x_raw is None or y_raw is None:
        return (None, None, str(point.get("type", "")))
    try:
        x = round(float(x_raw) * 1000.0)
        y = round(float(y_raw) * 1000.0)
    except (TypeError, ValueError):
        return (None, None, str(point.get("type", "")))
    return (x, y, str(point.get("type", "")))


def _lost_path_points(
    old_data: dict[str, Any], new_data: dict[str, Any]
) -> list[Any] | None:
    """Which cached path points an incoming payload no longer carries.

    ``None`` means nothing was lost. Otherwise the returned points fell out of
    the payload and have to be archived to stay on the map — the whole cached
    path (the firmware cleared it on a dock, or replaced it with a new path
    id) or just its head (the firmware serves a bounded window of the current
    path and the window slid forward, issue #326). The first surviving point
    is included in a partial head so the archived track and the still-live one
    touch instead of leaving a seam.

    The comparison must not be naive equality of the point lists: the firmware
    rewrites the current path *in place* — the provisional live tail point
    moves between pushes, and a long path gets decimated wholesale — and
    calling every such rewrite "lost" re-archived the whole track on every
    push, burying the earlier legs under duplicates until the budget evicted
    them (issues #326/#332). A rewrite is recognised by the payload keeping
    the same path ``id`` while still carrying most of the cached points; it
    loses nothing, because the payload still covers the same ground.
    """
    old_points = old_data.get("points")
    old_points = old_points if isinstance(old_points, list) else []
    new_points = new_data.get("points")
    new_points = new_points if isinstance(new_points, list) else []
    if not old_points:
        return None
    if not new_points:
        return old_points  # cleared: the firmware docked and reset the path
    old_keys = [_raw_path_point_key(point) for point in old_points]
    new_keys = [_raw_path_point_key(point) for point in new_points]
    # Continuation: the payload still starts with the cached track. The last
    # cached point is exempt from the comparison — it is the provisional live
    # position, rewritten in place by the next push.
    core = old_keys[:-1]
    if len(new_keys) >= len(core) and new_keys[: len(core)] == core:
        return None
    # A slid window: the payload resumes at a later cached point and carries
    # the whole surviving tail (again bar the provisional last point).
    start = 1
    for _ in range(MAX_PATH_WINDOW_PROBES):
        try:
            offset = old_keys.index(new_keys[0], start)
        except ValueError:
            break
        tail = old_keys[offset:-1]
        if len(new_keys) >= len(tail) and new_keys[: len(tail)] == tail:
            return old_points[: offset + 1]
        start = offset + 1
    # The payload does not carry the cached track head-on. Same path id and
    # most cached points still present → an in-place rewrite (e.g. the path
    # decimated to stay bounded): nothing lost. Anything else — a new path id,
    # a payload sharing next to nothing with the cache — replaced the cached
    # leg, which would vanish from the map unless archived now.
    old_id = old_data.get("id")
    if old_id is not None and old_id == new_data.get("id"):
        new_key_set = set(new_keys)
        shared = sum(1 for key in old_keys if key in new_key_set)
        if 2 * len(new_points) >= len(old_points) and 3 * shared >= len(old_points):
            return None
    return old_points


# Self-sampled Wi-Fi heatmap (issue #200, approach B): the firmware exposes a
# wifi_signal_map_index in map_data but never serves the raster locally (probe
# 2026-07-23: no MQTT traffic even with the app's Wi-Fi map view open). So the
# hub builds its own map — every realtime pose is paired with the latest dp_109
# mower-side signal % and folded into a coarse grid via an exponential moving
# average, so later mows overwrite stale signal reality. Persisted per host,
# cleared on map change (cells are map-frame coordinates).
WIFI_CELL_MM = 1500
WIFI_EMA_ALPHA = 0.4
MAX_WIFI_CELLS = 4000

# Season heatmap: how many finished cycles have covered each patch of lawn.
# Finer than the Wi-Fi grid because the point is spotting a strip the mower
# keeps skipping, which is narrower than a signal gradient.
MOW_COUNT_CELL_MM = 500
MAX_MOW_COUNT_CELLS = 12000
MOW_COUNT_STORE_VERSION = 1
MOW_COUNT_SAVE_DELAY = 15.0  # seconds
WIFI_MAP_STORE_VERSION = 1

# Fault hotspots: where the mower was standing when a fault appeared. Bounded
# so a season of faults cannot grow without limit, and coarse enough that
# repeated stalls at the same obstacle collapse into one marker instead of a
# smear of near-identical points.
MAX_FAULT_HOTSPOTS = 60
FAULT_HOTSPOT_MERGE_MM = 500.0
FAULT_STORE_VERSION = 1
FAULT_SAVE_DELAY = 10.0  # seconds

# Wear-forecast anchors: one (timestamp, counter value) pair per maintenance
# counter, kept on disk so the observation window survives restarts.
WEAR_STORE_VERSION = 1
WEAR_SAVE_DELAY = 30.0  # seconds
# A forecast is only offered once the anchor is this old AND the counter has
# actually advanced — extrapolating from a few minutes of a device that mows
# for two hours a week would be a guess dressed up as a date.
WEAR_MIN_WINDOW_SECONDS = 24 * 3600.0
WIFI_MAP_SAVE_DELAY = 30.0  # seconds
PASSAGE_STORE_VERSION = 1
PASSAGE_SAVE_DELAY = 30.0

# Safety-breach history is derived only from mower-served map geometry and
# mower-reported poses. It is bounded and live warnings decay.
SAFETY_STORE_VERSION = 1
SAFETY_SAVE_DELAY = 10.0
SAFETY_HISTORY_MAXLEN = 20
SAFETY_WARNING_TIMEOUT = 10 * 60.0

# Map-integrity baseline: one normalized snapshot of the current map.  The
# baseline is persisted so a restart does not erase the comparison point, but
# a restored snapshot is revalidated against a live complete-map report before
# it may produce an alert.
MAP_INTEGRITY_STORE_VERSION = 1
BATTERY_HEALTH_STORE_VERSION = 1
BATTERY_HEALTH_SAVE_DELAY = 30.0
PREFLIGHT_STORE_VERSION = 1
PREFLIGHT_SAVE_DELAY = 30.0
ZONE_POLICY_STORE_VERSION = 1


# Overlapping-subscription duplicate suppression.
#
# _async_on_connected subscribes "#" (broker-wide discovery: the mower's
# internal commander acks on topics outside the documented namespace) *in
# addition to* the specific filters — "data_point/+/robot", the map/path meta
# topics, the pose topic and so on. MQTT 3.1.1 §3.3.5 leaves it to the server
# whether a publish matching several of a client's subscriptions is delivered
# once or once per subscription, and the common brokers (mosquitto among them)
# deliver one copy per matching subscription. Every documented topic therefore
# arrives twice: two JSON parses, two callback fan-outs, two state writes per
# entity, and the ~2 Hz pose effectively handled at 4 Hz.
#
# The copies come out of one broker flush microseconds apart, whereas the
# fastest topic the device republishes at all is the pose at 2 Hz (500 ms). A
# byte-identical payload repeating on the same topic within this window is
# therefore a redelivery and not new information, and is dropped. The window
# sits an order of magnitude away from both figures on purpose.
MQTT_DUPLICATE_WINDOW = 0.2
# Bound on the per-topic memory of the check. The "#" subscription can surface
# arbitrarily many topics, so the map is an LRU rather than an unbounded dict.
MQTT_DUPLICATE_TRACKED_TOPICS = 256


def _decompress_and_parse(raw: bytes) -> Any:
    """Decompress (if gzip) and JSON-parse a fetched map/path body.

    Runs in the executor: ha_map_v1/ha_path_v1 bodies grow with session
    length, and parsing them on the event loop stalls it for tens of
    milliseconds on small hosts.
    """
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


def _error_codes(errors: list[Any]) -> list[int]:
    """Integer codes from a dp_116 ``error_list``, skipping malformed entries.

    The list is undocumented, so anything that is not a ``{"code": int}``
    mapping is dropped rather than trusted.
    """
    codes: list[int] = []
    for entry in errors:
        if isinstance(entry, dict):
            code = entry.get("code")
            if isinstance(code, int) and not isinstance(code, bool):
                codes.append(code)
    return codes


def _make_unsubscriber[CallbackT](
    callbacks: list[CallbackT], callback: CallbackT
) -> Callable[[], None]:
    """Build an unsubscribe callable removing ``callback`` from ``callbacks``.

    Idempotent: calling the returned callable more than once (or after the
    callback was removed elsewhere) is a no-op instead of a ValueError.
    """

    def _unsubscribe() -> None:
        try:
            callbacks.remove(callback)
        except ValueError:
            pass  # already removed

    return _unsubscribe


class Mission(Enum):
    MISSION_IDLE = "MISSION_IDLE"
    MISSION_RECHARGE = "MISSION_RECHARGE"
    MISSION_GLOBAL_CLEAN = "MISSION_GLOBAL_CLEAN"
    MISSION_BUILD_MAP = "MISSION_BUILD_MAP"
    MISSION_BUILD_MAP_AND_CLEAN = "MISSION_BUILD_MAP_AND_CLEAN"
    MISSION_TEMPORARY_CLEAN = "MISSION_TEMPORARY_CLEAN"
    MISSION_BACK_TO_STARTING_POINT = "MISSION_BACK_TO_STARTING_POINT"
    MISSION_REMOTE_CONTROL_CLEAN = "MISSION_REMOTE_CONTROL_CLEAN"
    MISSION_SCHEDULE_GLOBAL_CLEAN = "MISSION_SCHEDULE_GLOBAL_CLEAN"
    MISSION_SCHEDULE_BUILD_MAP_AND_CLEAN = "MISSION_SCHEDULE_BUILD_MAP_AND_CLEAN"
    MISSION_SELECT_REGION_CLEAN = "MISSION_SELECT_REGION_CLEAN"
    MISSION_CREATE_CUSTOM_PASSAGE = "MISSION_CREATE_CUSTOM_PASSAGE"
    MISSION_BACKUP_MAP = "MISSION_BACKUP_MAP"
    MISSION_RELOCATE_BASE_STATION = "MISSION_RELOCATE_BASE_STATION"
    MISSION_USER_AUTO_CALIBRATION = "MISSION_USER_AUTO_CALIBRATION"
    MISSION_RESTORE_BACKUP_MAP = "MISSION_RESTORE_BACKUP_MAP"
    MISSION_SCHEDULE_SELECT_REGION_CLEAN = "MISSION_SCHEDULE_SELECT_REGION_CLEAN"
    MISSION_DRAW_REGION_CLEAN = "MISSION_DRAW_REGION_CLEAN"
    MISSION_EDGE_TRIM_CLEAN = "MISSION_EDGE_TRIM_CLEAN"
    MISSION_UPDATE_BACKUP_MAP = "MISSION_UPDATE_BACKUP_MAP"


MAP_MUTATION_MISSIONS = frozenset(
    {
        Mission.MISSION_BUILD_MAP,
        Mission.MISSION_BUILD_MAP_AND_CLEAN,
        Mission.MISSION_SCHEDULE_BUILD_MAP_AND_CLEAN,
        Mission.MISSION_BACKUP_MAP,
        Mission.MISSION_RELOCATE_BASE_STATION,
        Mission.MISSION_USER_AUTO_CALIBRATION,
        Mission.MISSION_RESTORE_BACKUP_MAP,
        Mission.MISSION_UPDATE_BACKUP_MAP,
    }
)


class SubMission(Enum):
    SUB_MISSION_IDLE = "SUB_MISSION_IDLE"
    SUB_MISSION_RELOCATION = "SUB_MISSION_RELOCATION"
    SUB_MISSION_RETURN_TO_BASE = "SUB_MISSION_RETURN_TO_BASE"
    SUB_MISSION_OUT_OF_STATION = "SUB_MISSION_OUT_OF_STATION"
    SUB_MISSION_REMOTE_CONTROL = "SUB_MISSION_REMOTE_CONTROL"
    SUB_MISSION_SAVING_MAP = "SUB_MISSION_SAVING_MAP"
    SUB_MISSION_SETTING_BLADE_HEIGHT = "SUB_MISSION_SETTING_BLADE_HEIGHT"
    SUB_MISSION_CHARGING = "SUB_MISSION_CHARGING"
    SUB_MISSION_REMOTE_CONTROL_CLEAN = "SUB_MISSION_REMOTE_CONTROL_CLEAN"
    SUB_MISSION_DEFOGGING = "SUB_MISSION_DEFOGGING"
    SUB_MISSION_WAIT_FOR_DAYLIGHT = "SUB_MISSION_WAIT_FOR_DAYLIGHT"
    SUB_MISSION_COOLING_DOWN_MOTOR = "SUB_MISSION_COOLING_DOWN_MOTOR"
    SUB_MISSION_WAIT_FOR_RAIN_TO_STOP = "SUB_MISSION_WAIT_FOR_RAIN_TO_STOP"
    SUB_MISSION_FLEXIBLE_STATION_WAIT = "SUB_MISSION_FLEXIBLE_STATION_WAIT"


class MissionState(Enum):
    MISSION_STATE_IDLE = "MISSION_STATE_IDLE"
    MISSION_STATE_RUNNING = "MISSION_STATE_RUNNING"
    MISSION_STATE_PAUSE = "MISSION_STATE_PAUSE"
    MISSION_STATE_ABORT = "MISSION_STATE_ABORT"
    MISSION_STATE_COMPLETE = "MISSION_STATE_COMPLETE"


class PowerMode(Enum):
    POWER_MODE_RUNNING = "POWER_MODE_RUNNING"
    POWER_MODE_STANDBY = "POWER_MODE_STANDBY"
    POWER_MODE_HIBERNATE = "POWER_MODE_HIBERNATE"


class BackToStationReason(Enum):
    BACK_TO_STATION_REASON_NONE = "BACK_TO_STATION_REASON_NONE"
    BACK_TO_STATION_REASON_LOW_BATTERY = "BACK_TO_STATION_REASON_LOW_BATTERY"
    BACK_TO_STATION_REASON_RAINING = "BACK_TO_STATION_REASON_RAINING"
    BACK_TO_STATION_REASON_MOW_MOTOR_OVERHEAT = (
        "BACK_TO_STATION_REASON_MOW_MOTOR_OVERHEAT"
    )
    BACK_TO_STATION_REASON_WHEEL_OVERHEAT = "BACK_TO_STATION_REASON_WHEEL_OVERHEAT"
    BACK_TO_STATION_REASON_NIGHT_TIME = "BACK_TO_STATION_REASON_NIGHT_TIME"
    # Newer firmware: docked while waiting out the rain delay after rain stopped
    BACK_TO_STATION_REASON_WAIT_AFTER_RAIN_STOP = (
        "BACK_TO_STATION_REASON_WAIT_AFTER_RAIN_STOP"
    )


# Missions that count as an active mowing job / a recharge run. Used both
# for the command decision logic here and the activity mapping in the
# lawn mower entity.
MOW_MISSIONS: tuple[Mission, ...] = (
    Mission.MISSION_GLOBAL_CLEAN,
    Mission.MISSION_BUILD_MAP,
    Mission.MISSION_BUILD_MAP_AND_CLEAN,
    Mission.MISSION_TEMPORARY_CLEAN,
    Mission.MISSION_SELECT_REGION_CLEAN,
    Mission.MISSION_DRAW_REGION_CLEAN,
    Mission.MISSION_EDGE_TRIM_CLEAN,
    Mission.MISSION_SCHEDULE_GLOBAL_CLEAN,
    Mission.MISSION_SCHEDULE_BUILD_MAP_AND_CLEAN,
    Mission.MISSION_SCHEDULE_SELECT_REGION_CLEAN,
)

RECHARGE_MISSIONS: tuple[Mission, ...] = (
    Mission.MISSION_RECHARGE,
    Mission.MISSION_BACK_TO_STARTING_POINT,
)


def compute_phase(hub: TerraMowHub, *, connection_error_is_error: bool) -> str:
    """Map the hub's mission state onto a semantic phase string.

    Shared by the lawn-mower activity mapping and the event entity's phase
    detection so the two can never disagree. ``connection_error_is_error``
    is the one intentional difference between them: the lawn mower surfaces
    a lost MQTT connection as its ERROR activity, while the event entity
    ignores it — a dropped connection is routine (mower asleep/docked/after
    a DHCP IP change) and must not fire a spurious error event every cycle.

    Returns one of ``"error"``, ``"mowing"``, ``"paused"``, ``"returning"``
    or ``"docked"``.

    A fault is read from ``has_active_error`` (both the dp_107 ``has_error``
    flag and a non-empty dp_116 error list), because some faults populate only
    one of the two signals (issue #171).
    """
    # A lost connection is an error unless it is the reboot that finishes a
    # firmware install the device announced (issue #208).
    lost = hub.connection_error and not hub.is_firmware_reboot_expected
    if (connection_error_is_error and lost) or hub.has_active_error:
        return "error"
    if hub.mission_state == MissionState.MISSION_STATE_RUNNING:
        if hub.mission in MOW_MISSIONS:
            if hub.sub_mission == SubMission.SUB_MISSION_FLEXIBLE_STATION_WAIT:
                # Waiting at the base station, equivalent to paused
                return "paused"
            if hub.sub_mission == SubMission.SUB_MISSION_SAVING_MAP:
                # Saving the map, equivalent to finished
                return "docked"
            return "mowing"
        if hub.mission in RECHARGE_MISSIONS:
            return "returning"
        return "docked"
    if hub.mission_state == MissionState.MISSION_STATE_PAUSE:
        return "paused"
    return "docked"


class _MetaFetchChannel:
    """State for one map/path/history-path meta-fetch pipeline.

    The three channels share the exact same seq/etag/retry/pending
    bookkeeping (see ``TerraMowHub._async_handle_meta``); only how the
    fetched data is applied differs (``apply_data``). ``label`` names the
    channel in log messages.
    """

    def __init__(
        self, label: str, apply_data: Callable[[dict[str, Any]], None]
    ) -> None:
        self.label = label
        self.apply_data = apply_data
        self.seq = -1  # highest successfully fetched seq (-1 = none yet)
        self.etag: str | None = None  # ETag for conditional HTTP fetches
        self.pending_meta: dict[str, Any] | None = None  # meta queued during a fetch
        self.retry_meta: dict[str, Any] | None = None  # meta to retry after a failure
        self.retry_count = 0
        self.retry_task: asyncio.Task[Any] | None = None
        self.no_seq_last_fetch = 0.0  # throttle timestamp for seq-less metas
        self.fetching = False  # a fetch for this channel is in flight


# paho-compatible publish return codes (the tiny slice the hub still uses).
_MQTT_ERR_SUCCESS = 0
_MQTT_ERR_NO_CONN = 4


class _MqttMessage:
    """Topic/payload pair in the shape ``on_mqtt_message`` consumes."""

    __slots__ = ("payload", "topic")

    def __init__(self, topic: str, payload: bytes) -> None:
        self.topic = topic
        self.payload = payload


class _PublishResult:
    """Mimics the ``rc`` surface of paho's ``MQTTMessageInfo``."""

    __slots__ = ("rc",)

    def __init__(self, rc: int) -> None:
        self.rc = rc


class _HubMqttClient:
    """Sync facade over the hub's live aiomqtt connection.

    Presents the minimal paho-like surface the command path relies on —
    ``is_connected()`` plus ``publish()`` returning an object with ``rc`` —
    so command senders stay synchronous and callable from both the event
    loop (async entity methods) and executor threads (the lawn mower's
    sync service methods), exactly like paho's thread-safe ``publish``
    allowed. Delivery happens on the event loop; a failure after handoff
    can only surface asynchronously, so it is logged.
    """

    def __init__(self, hub: TerraMowHub) -> None:
        self._hub = hub

    def is_connected(self) -> bool:
        """Return whether the MQTT connection is currently established."""
        return self._hub._aiomqtt_client is not None

    def publish(self, topic: str, payload: str, qos: int = 0) -> _PublishResult:
        """Queue a publish onto the event loop and report acceptance."""
        client = self._hub._aiomqtt_client
        if client is None:
            return _PublishResult(_MQTT_ERR_NO_CONN)

        async def _async_publish() -> None:
            try:
                await client.publish(topic, payload, qos=qos)
            except aiomqtt.MqttError as err:
                _LOGGER.error("MQTT publish to %s failed: %s", topic, err)

        hass = self._hub.hass
        try:
            running: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is hass.loop:
            hass.async_create_task(_async_publish())
        else:
            # Called from an executor thread (sync lawn-mower commands).
            asyncio.run_coroutine_threadsafe(_async_publish(), hass.loop)
        return _PublishResult(_MQTT_ERR_SUCCESS)


class TerraMowHub:
    """Owns the MQTT connection, protocol state and device commands."""

    def __init__(
        self,
        basic_data: TerraMowBasicData,
        hass: HomeAssistant,
    ) -> None:
        """Initialize the hub."""
        self.basic_data = basic_data
        self.host = basic_data.host
        self.password = basic_data.password
        self.hass = hass
        # Sync facade entities/commands publish through; the live aiomqtt
        # client behind it only exists while the runner task is connected.
        self.mqtt_client: _HubMqttClient | None = None
        self._aiomqtt_client: aiomqtt.Client | None = None
        self._mqtt_task: asyncio.Task[None] | None = None
        self._stop_event = threading.Event()  # Set on shutdown; gates retries
        self.callbacks: dict[
            int, list[Callable[..., Any]]
        ] = {}  # Stores dp_id and its list of callback functions
        self.map_callbacks: list[
            Callable[..., Any]
        ] = []  # Stores map info callback functions
        self.pose_callbacks: list[
            Callable[..., Any]
        ] = []  # Stores pose callback functions
        self.path_callbacks: list[
            Callable[..., Any]
        ] = []  # Stores path data callback functions
        self.history_path_callbacks: list[
            Callable[..., Any]
        ] = []  # Stores history path data callback functions
        self.coverage_callbacks: list[
            Callable[..., Any]
        ] = []  # Notified when the archived tracks / cycle coverage change
        self._state_listeners: list[
            Callable[[], None]
        ] = []  # State change listeners (connection state, dp_107, model)
        self.connection_error = (
            False  # Whether the MQTT connection is in an error state
        )
        self._pending_serial: str | None = (
            None  # dp_102 serial parked during entry setup
        )
        self._map_info: dict[str, Any] = {}  # Stores the current map info
        self._map_data: dict[str, Any] = {}  # Stores map data fetched over HTTP
        self._path_data: dict[str, Any] = {}  # Stores path data fetched over HTTP
        self._history_path_data: dict[
            str, Any
        ] = {}  # Stores history path data fetched over HTTP
        # Mow tracks archived from earlier in the running session, preserved
        # across the firmware clearing the realtime path on a mid-session
        # recharge dock (issue #214).
        self._session_path_segments: list[list[dict[str, Any]]] = []
        # The cached path payload left over when a session ended (matched by
        # identity). The firmware keeps serving the finished job's final leg
        # until the next job replaces it; archiving that replacement would
        # carry the old job's mowed area into the new one (issue #326).
        self._finished_session_path: dict[str, Any] | None = None
        # Disk persistence of the archived segments (issue #239). Restored
        # segments are parked here until dp_113 confirms the session is still
        # open; the store is created lazily so unit tests without a real hass
        # never touch it.
        self._session_path_store: Store[dict[str, Any]] | None = None
        self._restored_session_paths: list[list[dict[str, Any]]] | None = None
        self._restored_map_id: Any = None
        # Cycle-level mowed coverage (issue #202): superset of the session
        # segments, kept across sessions until the cycle ends (see above).
        self._coverage_segments: list[list[dict[str, Any]]] = []
        # Zone id -> ISO timestamp of the last pose observed inside that zone.
        self._zone_last_seen: dict[int, str] = {}
        self._zone_sampled_at: float | None = None
        self._coverage_cycle_done = False
        # Self-sampled Wi-Fi heatmap (issue #200): grid cell -> EMA signal %.
        self._wifi_cells: dict[tuple[int, int], float] = {}
        self._wifi_map_id: Any = None  # map the cells belong to
        self._wifi_map_rev = 0  # bumped on visible cell changes
        self._wifi_map_store: Store[dict[str, Any]] | None = None
        # Where faults happened: {x, y, code, count, last_seen} in map-frame
        # millimetres, accumulated across sessions.
        self._fault_hotspots: list[dict[str, Any]] = []
        self._fault_store: Store[dict[str, Any]] | None = None
        self._fault_map_id: Any = None
        # Grid cell -> how many finished cycles covered it (season heatmap).
        self._mow_counts: dict[tuple[int, int], int] = {}
        self._mow_count_store: Store[dict[str, Any]] | None = None
        self._mow_count_map_id: Any = None
        # Counter key -> (ISO timestamp, counter value) observed then. The
        # oldest surviving sample per counter; the wear forecast is the line
        # through it and the current reading.
        self._wear_anchors: dict[str, tuple[str, int]] = {}
        self._wear_store: Store[dict[str, Any]] | None = None
        self._passage_reliability = PassageReliabilityTracker()
        self._passage_store: Store[dict[str, Any]] | None = None
        self._safety_store: Store[dict[str, Any]] | None = None
        self._safety_map_id: Any | None = None
        self._safety_previous: tuple[tuple[float, float], float] | None = None
        self._safety_pending: dict[str, int] = {}
        self._safety_active: dict[str, dict[str, Any]] = {}
        self._safety_history: list[dict[str, Any]] = []
        self._safety_indeterminate = False
        # Last verified map geometry and its comparison state (issue #314).
        # The snapshot contains only geometry parsed by map_scene; unsupported
        # shapes remain in the existing geometry diagnostics.
        self._map_integrity_store: Store[dict[str, Any]] | None = None
        self._map_integrity_baseline: dict[str, Any] | None = None
        self._map_integrity_restored = False
        self._map_integrity_state: dict[str, Any] = {"status": "unknown"}
        self._battery_health = BatteryHealthTracker()
        self._battery_health_store: Store[dict[str, Any]] | None = None
        self._mission_preflight = MissionPreflightTracker()
        self._preflight_store: Store[dict[str, Any]] | None = None
        self._zone_policy_store: Store[dict[str, Any]] | None = None
        self._zone_policies: dict[int, dict[str, Any]] = {}
        self._last_zone_plan: dict[str, Any] | None = None
        self._pose: dict[str, Any] = {}  # Stores the real-time pose
        # One meta-fetch channel per HTTP-backed resource; each bundles the
        # seq/etag/retry/pending bookkeeping for its meta topic.
        self._map_channel = _MetaFetchChannel("map", self._apply_map_data)
        self._path_channel = _MetaFetchChannel("path", self._apply_path_data)
        self._history_path_channel = _MetaFetchChannel(
            "history path", self._apply_history_path_data
        )
        self._meta_channels: tuple[_MetaFetchChannel, ...] = (
            self._map_channel,
            self._path_channel,
            self._history_path_channel,
        )
        self._meta_topic_channels: dict[str, _MetaFetchChannel] = {
            MAP_META_TOPIC: self._map_channel,
            PATH_META_TOPIC: self._path_channel,
            PATH_HISTORY_META_TOPIC: self._history_path_channel,
        }
        self._no_seq_min_interval = 5.0
        self._global_params: dict[str, Any] = {}  # Stores dp_155 global work parameters
        self._map_status: dict[str, Any] = {}  # Stores dp_117 map status
        self._current_work_data: dict[str, Any] = {}  # Stores dp_113 current work data
        self._statistics_data: dict[str, Any] = {}  # Stores dp_124 work statistics data
        self._base_station_time: dict[
            str, Any
        ] = {}  # Stores dp_125 base station usage time
        self._blade_time: dict[str, Any] = {}  # Stores dp_126 blade usage time
        self._schedule_data: dict[str, Any] = {}  # Stores dp_138 upcoming schedule
        self._battery_status: dict[str, Any] = {}  # Store dp_108 battery status
        self._battery_level: int | None = None  # Store dp_8 battery percentage
        self._robot_info: dict[str, Any] = {}  # Store dp_102 device/network info
        self._component_versions: dict[
            str, Any
        ] = {}  # Store dp_129 component firmware versions
        self._error_list: list[Any] = []  # Store dp_116 active error list
        # Codes of the last complete dp_116 list received on the *current*
        # connection; None until one arrives (see fault_snapshot_codes).
        self._fault_snapshot_codes: frozenset[int] | None = None
        # Whether a dp_107 mission report arrived on the *current* connection
        # (see mission_status_reported).
        self._mission_status_reported = False
        # Maintenance-counter resets (dp_125/dp_126) waiting for the counter
        # to report zero (see async_reset_maintenance_counter).
        self._counter_reset_waiters: dict[int, asyncio.Future[None]] = {}
        self._active_error_code: int | None = None  # Store dp_115 latest error code
        self._event_list: list[Any] = []  # Store dp_123 event log
        self._cellular_info: dict[str, Any] = {}  # Store dp_135 cellular/4G info
        self._environment_info: dict[str, Any] = {}  # Store dp_152 environment/status
        self._weather_info: dict[str, Any] = {}  # Store dp_157 extreme-weather warning
        self._operating_modes: dict[str, Any] = {}  # Store dp_154 operating modes
        self._advanced_settings: dict[str, Any] = {}  # Store dp_150 advanced settings
        self._full_schedule: dict[
            str, Any
        ] = {}  # Store dp_122 full weekly schedule list
        # protobuf JSON may report an all-default (empty) schedule list, so
        # "no list yet" needs its own flag rather than ``not _full_schedule``.
        self._full_schedule_received = False
        # seqs of our own in-flight dp_122 switch/GET requests, so their
        # replies are not mistaken for another client's change.
        self._schedule_own_seqs: set[int] = set()
        self._schedule_switch_lock = asyncio.Lock()
        self._state_flag_134: dict[str, Any] = {}  # Store dp_134 undecoded binary flag
        self._map_save_progress: dict[str, Any] = {}  # Store dp_118 map-save progress %
        self._wifi_signal: int | None = None  # Store dp_109 Wi-Fi signal %
        # Monotonic timestamp when the current SAVING_MAP episode began, used to
        # decay the displayed sub_mission / mission_state back to idle once the
        # save finishes (issue #142). None whenever the raw sub_mission is not
        # SAVING_MAP.
        self._map_save_started_at: float | None = None
        # The mow mission currently in progress at a session level, latched so
        # the "active job" view survives a mid-session dock where the firmware
        # resets the raw mission to IDLE (follow-up to #142). ``_idle_since`` is
        # the monotonic timestamp the device went idle while that job was
        # latched, bounding how long the latch lingers; None while working.
        self._active_mow_mission: Mission | None = None
        self._active_mow_idle_since: float | None = None
        # How the last mow session ended ("completed" / "aborted"), latched at
        # the dp_107 COMPLETE/ABORT frame that clears the mission latch and
        # held until the next session starts. Drives the session sensors'
        # completion/reset behaviour (issues #204/#207).
        self._session_outcome: str | None = None
        # Snapshot of the last finished mow session (mow-report image).
        self._last_mow_report: dict[str, Any] | None = None
        self._task_status: dict[str, Any] = {}  # Store dp_107 task status raw payload
        self._seen_unknown_dp_ids: set[int] = (
            set()
        )  # Unknown data points already logged
        # Bounded per-dp change history (epoch, payload) for undocumented dps, so
        # a single diagnostics export reveals how dynamic values move over time.
        self._unknown_dp_history: dict[int, deque[tuple[float, str]]] = {}
        # Latest raw payload seen for each unhandled data point, surfaced in
        # diagnostics so undocumented dps can be identified from real data.
        self._unknown_dp_payloads: dict[int, str] = {}
        self._device_model: str = (
            "TerraMow S1200"  # Default model name, kept for backward compatibility
        )
        # Entities reach the hub through this attribute; the name is kept
        # from the time the lawn mower entity itself played the hub role.
        self.basic_data.lawn_mower = self

        # Robot state
        self.mission = Mission.MISSION_IDLE
        self.sub_mission = SubMission.SUB_MISSION_IDLE
        self.mission_state = MissionState.MISSION_STATE_IDLE
        self._is_robot_navi_located: bool | None = None
        self._is_upgrading: bool | None = None
        # monotonic time dp_107 ``is_upgrading`` last turned true (None = not upgrading)
        self._upgrading_since: float | None = None
        # last value of is_firmware_reboot_expected the listeners were told about
        self._reboot_expected_notified = False
        self._power_mode: str | None = None

        # Command acknowledgements: confirmed commands park a future here
        # keyed by their seq; on_command_ack (dp_119 ``code``) or
        # on_command_reply (same-dp ``ret`` on dp_103/105/106) resolves it.
        # Only touched from the event loop.
        self._pending_acks: dict[int, asyncio.Future[int]] = {}
        self._last_command_ack: dict[str, Any] = {}  # Last ack/reply (diagnostics)
        # Captured app-direction writes (epoch, topic, payload) — source
        # material for documenting undocumented write formats (schedule etc.).
        self._app_dp_captures: deque[tuple[float, str, str]] = deque(maxlen=50)
        # Messages seen on topics outside the documented namespace (via the
        # "#" discovery subscription): (epoch, topic, payload) — bounded.
        self._unknown_topic_captures: deque[tuple[float, str, str]] = deque(maxlen=50)
        # Overlapping-subscription duplicate suppression: last (payload,
        # monotonic time) per topic, plus a per-topic count of what was
        # dropped. See _is_duplicate_delivery.
        self._last_delivery: OrderedDict[str, tuple[str, float]] = OrderedDict()
        self._duplicate_deliveries: Counter[str] = Counter()

        self.cmd_seq = random.randint(
            0, 0xFFFFFFFF
        )  # Generate a random command sequence number
        # get_cmd_seq is reachable from the event loop and from executor
        # threads (sync command senders), so the increment must be atomic
        # to avoid handing out a duplicate seq.
        self._cmd_seq_lock = threading.Lock()

        self._control_interval = 1.0  # Control interval time
        # Start outside the rate-limit window so the first command after a
        # (re)load is accepted instead of erroring for a second.
        self._last_control_time = time.monotonic() - self._control_interval

        _LOGGER.debug("TerraMowHub created with host %s", self.host)

    @property
    def device_model(self) -> str:
        """Return the device model."""
        return self._device_model

    @device_model.setter
    def device_model(self, model_name: str) -> None:
        """Update the device model."""
        self._device_model = model_name

    def diagnostics_snapshot(self) -> dict[str, Any]:
        """Return copies of the unknown-dp bookkeeping for the diagnostics export.

        Message handling appends to these structures while an export can be
        awaited mid-iteration; handing out copies keeps the export from
        iterating live objects (a deque mutated during iteration raises
        RuntimeError).
        """
        return {
            "seen_unknown_dp_ids": sorted(self._seen_unknown_dp_ids),
            "unknown_dp_payloads": dict(self._unknown_dp_payloads),
            "unknown_dp_history": {
                dp_id: list(history)
                for dp_id, history in list(self._unknown_dp_history.items())
            },
            "last_command_ack": dict(self._last_command_ack),
            "app_dp_captures": list(self._app_dp_captures),
            "unknown_topic_captures": list(self._unknown_topic_captures),
            # Redeliveries dropped per topic since the last restart. Non-zero
            # means the broker really does fan one publish out across the
            # overlapping "#" and specific subscriptions — the evidence behind
            # MQTT_DUPLICATE_WINDOW. All-zero means it deduplicates itself and
            # the check is costing nothing.
            "duplicate_deliveries": dict(self._duplicate_deliveries),
        }

    def register_state_listener(
        self, listener: Callable[[], None]
    ) -> Callable[[], None]:
        """Register a listener called on connection/dp_107/model changes.

        Listeners historically had to be thread-safe (paho invoked them from
        its network thread); messages now arrive on the event loop, but the
        thread-safe idiom (``schedule_update_ha_state``) remains correct.

        Returns an idempotent unsubscribe callable removing the listener.
        """
        self._state_listeners.append(listener)
        return _make_unsubscriber(self._state_listeners, listener)

    def _notify_state_listeners(self) -> None:
        """Notify listeners about a state change."""
        # Iterate over a snapshot: a listener may (un)register others while
        # being notified, and iterating the live list would then raise
        # "list changed size during iteration".
        for listener in list(self._state_listeners):
            try:
                listener()
            except Exception as e:
                _LOGGER.error("Error in hub state listener: %s", e)

    def _set_connection_error(self, value: bool) -> None:
        """Track the MQTT connection state and notify on changes."""
        if self.connection_error != value:
            self.connection_error = value
            self._notify_state_listeners()

    def _dispatch(self, target: Callable[..., Any], *args: Any) -> None:
        """Schedule a handler onto the Home Assistant event loop from any thread.

        Non-loop threads (executor command paths) must never touch
        loop-bound APIs directly; the deprecated ``hass.add_job`` used to
        provide this bridge.
        Coroutine functions become tasks on the loop; plain callables run
        directly. ``call_soon_threadsafe`` is also safe when already called
        from the loop thread.
        """

        def _run_on_loop() -> None:
            try:
                if asyncio.iscoroutinefunction(target):
                    self.hass.async_create_task(target(*args))
                else:
                    target(*args)
            except Exception as err:
                _LOGGER.error("Error dispatching %s: %s", target, err)

        self.hass.loop.call_soon_threadsafe(_run_on_loop)

    def _dispatch_batch(self, targets: list[Callable[..., Any]], *args: Any) -> None:
        """Schedule a snapshot of handlers onto the event loop in one hop.

        A data point like dp_107 fans out to a dozen entity callbacks; one
        ``call_soon_threadsafe`` per callback costs a loop wakeup each.
        Batching keeps the exact per-callback semantics of ``_dispatch``
        (registration order, coroutine handlers become tasks in that order,
        one handler's error never stops the next) at a single hop.
        """
        if not targets:
            return

        def _run_on_loop() -> None:
            for target in targets:
                try:
                    if asyncio.iscoroutinefunction(target):
                        self.hass.async_create_task(target(*args))
                    else:
                        target(*args)
                except Exception as err:
                    _LOGGER.error("Error dispatching %s: %s", target, err)

        self.hass.loop.call_soon_threadsafe(_run_on_loop)

    def _can_accept_command(self) -> bool:
        """Check if control commands can be accepted"""
        now = time.monotonic()
        if now - self._last_control_time < self._control_interval:
            _LOGGER.info("Request too quick, skip it")
            return False
        self._last_control_time = now
        return True

    def _ensure_command_allowed(self) -> None:
        """Raise if a command arrives within the rate-limit window.

        Two commands less than ``_control_interval`` apart would otherwise be
        dropped silently, so the caller (and Home Assistant) never learns the
        command did not reach the mower. Surfacing it lets the automation retry.
        """
        if not self._can_accept_command():
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_rate_limited",
            )

    def start(self) -> None:
        """Start the MQTT connection task (called from the event loop)."""
        _LOGGER.info("Starting MQTT client, connecting to %s:%d", self.host, MQTT_PORT)
        _LOGGER.debug("MQTT connection params: username=%s", MQTT_USERNAME)

        # Register the hub's own dp handlers before the connection task starts,
        # so retained messages delivered right after connect cannot arrive
        # ahead of registration and be misfiled as undocumented data points.
        self.register_all_callbacks()

        self.mqtt_client = _HubMqttClient(self)
        self._mqtt_task = self.hass.async_create_background_task(
            self._async_mqtt_runner(), f"terramow_mqtt_{self.host}"
        )

        _LOGGER.debug("MQTT client startup completed")

    async def async_stop(self) -> None:
        """Stop the MQTT connection task and clean up resources."""
        _LOGGER.info("Stopping MQTT client")
        self._stop_event.set()
        for channel in self._meta_channels:
            self._reset_meta_retry(channel)
        self._reset_pending_meta()
        task = self._mqtt_task
        self._mqtt_task = None
        if task is not None:
            # Cancelling unwinds the runner's ``async with``, which sends the
            # MQTT DISCONNECT; await it so a reload/reconfigure never leaves a
            # half-open connection (or a still-reconnecting task) behind.
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                _LOGGER.exception("MQTT connection task died unexpectedly")

    def register_all_callbacks(self) -> None:
        """Register all callbacks for data points."""
        self.register_callback(107, self.on_mission_status)
        self.register_callback(155, self.on_global_params)
        self.register_callback(117, self.on_map_status)
        self.register_callback(113, self.on_current_work_data)
        self.register_callback(124, self.on_statistics_data)
        self.register_callback(125, self.on_base_station_time)
        self.register_callback(126, self.on_blade_time)
        self.register_callback(138, self.on_schedule_data)
        self.register_callback(108, self.on_battery_status)
        self.register_callback(8, self.on_battery_level)
        self.register_callback(102, self.on_device_info)
        self.register_callback(129, self.on_component_versions)
        self.register_callback(115, self.on_active_error_code)
        self.register_callback(116, self.on_error_list)
        self.register_callback(123, self.on_event_data)
        self.register_callback(135, self.on_cellular_info)
        self.register_callback(152, self.on_environment_info)
        self.register_callback(157, self.on_weather_info)
        self.register_callback(154, self.on_operating_modes)
        self.register_callback(122, self.on_full_schedule)
        self.register_callback(134, self.on_state_flag_134)
        self.register_callback(118, self.on_map_save_progress)
        self.register_callback(109, self.on_wifi_signal)
        self.register_callback(150, self.on_advanced_settings)
        self.register_callback(COMMAND_ACK_DP, self.on_command_ack)
        for dp_id in COMMAND_REPLY_DPS:
            self.register_callback(dp_id, partial(self.on_command_reply, dp_id=dp_id))
        self.register_callback(MAP_EDIT_DP, self.on_map_edit_reply)
        self.register_callback(COMPATIBILITY_INFO_DP, self.on_compatibility_info)

    async def on_global_params(self, payload: str) -> None:
        """Handle global parameter updates (dp_155)."""
        _LOGGER.debug("Raw global params payload: %s", payload)
        try:
            data = json.loads(payload)
            old_params = self._global_params
            self._global_params = data
            _LOGGER.debug("Global parameters updated: %s", data)

            # Check whether the main direction mode changed and notify the mode selector
            self._notify_mode_selector_if_changed(old_params, data)

        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_155: %s", payload)

    def _notify_mode_selector_if_changed(
        self, old_params: dict[str, Any], new_params: dict[str, Any]
    ) -> None:
        """Notify the mode selector if the main direction mode changed."""
        try:
            old_mode = (
                old_params.get("main_direction_angle_config", {}).get("mode")
                if old_params
                else None
            )
            new_mode = new_params.get("main_direction_angle_config", {}).get("mode")

            if new_mode and old_mode != new_mode:
                _LOGGER.debug(
                    "Main direction mode changed from %s to %s, notifying mode selector",
                    old_mode,
                    new_mode,
                )

                # Notify the mode selector via a Home Assistant event
                self.hass.bus.fire(
                    f"{DOMAIN}_device_mode_confirmed",
                    {
                        "device_host": self.host,
                        "confirmed_mode": new_mode,
                        "old_mode": old_mode,
                        "source": "device_feedback",
                    },
                )

        except Exception as e:
            _LOGGER.warning("Error notifying mode selector: %s", e)

    async def on_map_status(self, payload: str) -> None:
        """Handle map status updates (dp_117)."""
        _LOGGER.debug("Raw map status payload: %s", payload)
        try:
            data = json.loads(payload)
            self._map_status = data
            _LOGGER.debug("Map status updated: %s", data)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_117: %s", payload)

    async def on_current_work_data(self, payload: str) -> None:
        """Handle current work data updates (dp_113)."""
        _LOGGER.debug("Raw current work data payload: %s", payload)
        try:
            data = json.loads(payload)
            previous = self._current_work_data
            self._current_work_data = data
            self._observe_battery_health()
            self._observe_mission_preflight()
            if self._restored_session_paths is not None:
                # First counters after a restart decide the fate of the
                # persisted session path segments (issue #239).
                self._adopt_or_discard_restored_paths(data)
            self._maybe_release_latch_on_manual_end(data)
            self._maybe_start_new_cycle_on_counter_restart(previous, data)
            _LOGGER.debug("Current work data updated: %s", data)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_113: %s", payload)

    def _capture_mow_report(self, outcome: str) -> None:
        """Snapshot the session that just ended, for the mow-report image.

        Derived state (see the AGENTS.md contract): every field is copied from
        what the device reported for *this* session — the dp_113 counters plus
        the mow track already folded into the cycle coverage — at the moment
        the session ends. Nothing is synthesized, and nothing is read later:
        starting the next job restarts the device's counters and clears the
        coverage with them, so a lazily-read report would describe one
        session with another's geometry.

        Reset boundary: replaced by the next session's report and dropped on
        reload. It is deliberately not persisted — the report describes what
        this Home Assistant run observed, and a restored one could not be
        told apart from a live capture.
        """
        work = (
            self._current_work_data if isinstance(self._current_work_data, dict) else {}
        )

        def _number(key: str) -> float | None:
            try:
                value = work.get(key)
                return None if value is None else float(value)
            except (TypeError, ValueError):
                return None

        # clean_area/total_area are in units of 0.1 m² (same as the sensors).
        area = _number("clean_area")
        total = _number("total_area")
        self._last_mow_report = {
            "outcome": outcome,
            "finished_at": dt_util.utcnow(),
            "map_id": self._map_data.get("id"),
            "area_m2": None if area is None else round(area / 10, 1),
            "total_area_m2": None if total is None else round(total / 10, 1),
            "duration_min": _number("work_duration"),
            "job_type": work.get("type") or None,
            # The finished cycle's mow track: copied, because the next session
            # start clears the live coverage.
            "coverage_segments": [list(segment) for segment in self._coverage_segments],
        }

    @property
    def last_mow_report(self) -> dict[str, Any] | None:
        """Snapshot of the last mow session, or None before one ended."""
        return self._last_mow_report

    @staticmethod
    def _work_counters_positive(work: dict[str, Any]) -> bool:
        """Whether the dp_113 session counters show work done this session."""
        for key in ("clean_area", "work_duration"):
            try:
                if float(work.get(key) or 0) > 0:
                    return True
            except (TypeError, ValueError):
                continue
        return False

    def _work_session_open(self) -> bool:
        """Whether the last dp_113 frame describes a still-open mow session.

        The same signal `_adopt_or_discard_restored_paths` uses: non-zero
        session counters without the completion flag.
        """
        work = self._current_work_data
        if not isinstance(work, dict):
            return False
        return work.get("is_completed") is not True and self._work_counters_positive(
            work
        )

    def _maybe_release_latch_on_manual_end(self, work: dict[str, Any]) -> None:
        """End the active-job latch when the app manually ends the job.

        Ending a job in the vendor app ("End job / clear auto-mode progress")
        zeroes the dp_113 counters without ever sending
        ``MISSION_STATE_COMPLETE`` (live capture 2026-07-21, see
        data_point_unofficial.md). Without this the **Active job** sensor kept
        reporting the mow mission for up to the 6 h display timeout after the
        job was already over (issue #206). Only the confirmed signature
        releases the latch: docked-idle, counters zeroed, no completion flag —
        a mid-session recharge dock keeps its non-zero counters and a fresh
        session start is not docked-idle, so neither is affected.
        """
        if (
            self._active_mow_mission is None
            or self.mission != Mission.MISSION_IDLE
            or work.get("is_completed") is True
            or self._work_counters_positive(work)
        ):
            return
        _LOGGER.debug(
            "dp_113 counters zeroed while docked-idle: manual job end, "
            "releasing the active-job latch"
        )
        self._session_outcome = "aborted"
        # Capture the report while the coverage still holds this session's
        # track — the lines below drop it.
        self._capture_mow_report("aborted")
        self._active_mow_mission = None
        self._active_mow_idle_since = None
        self._session_path_segments = []
        # The user chose "clear auto-mode progress" — mirror the app and drop
        # the accumulated cycle coverage as well (issue #202). The cached
        # path belongs to the job that just ended, so its eventual
        # replacement must not archive it into the next one (issue #326).
        self._finished_session_path = self._path_data
        self._coverage_segments = []
        self._coverage_cycle_done = False
        self._schedule_session_path_save()

    def _maybe_start_new_cycle_on_counter_restart(
        self, previous: dict[str, Any], current: dict[str, Any]
    ) -> None:
        """Clear the cycle coverage when the device restarts its counters.

        The completion flag cannot mark the end of a cycle on its own. The
        firmware sends ``MISSION_STATE_COMPLETE`` when it docks for the night
        on an unfinished lawn and it sometimes never sends it at all, so the
        cycle-done latch is either set when the job is really only paused or
        missing when the job is really over. Both were reported on the same
        lawn within ten days: a new session drawn on top of the previous one's
        coverage, and a resumed session losing everything mowed the day before
        (issue #214).

        The dp_113 counters do not have that ambiguity. They keep their final
        value after a job ends — a mower idle since yesterday still reports the
        area it mowed then — and the device zeroes them only when it actually
        starts a new job. A drop from positive to zero is therefore the
        device's own statement that a fresh cycle began, and that is when the
        old coverage has to go.

        Restricted to a running mow mission on purpose: the same drop while
        docked and idle is the vendor app's "end job / clear progress", which
        ``_maybe_release_latch_on_manual_end`` already handles.
        """
        if self.mission not in MOW_MISSIONS:
            return
        if not self._work_counters_positive(previous):
            return
        if self._work_counters_positive(current):
            return
        if not self._coverage_segments and not self._session_path_segments:
            self._coverage_cycle_done = False
            return
        _LOGGER.debug(
            "dp_113 counters restarted while mowing: new cycle, "
            "dropping %d coverage and %d session segments",
            len(self._coverage_segments),
            len(self._session_path_segments),
        )
        # The cached path belongs to the job that just ended; its eventual
        # replacement must not be archived into this one (issue #326).
        self._finished_session_path = self._path_data
        self._coverage_segments = []
        self._session_path_segments = []
        self._coverage_cycle_done = False
        self._schedule_session_path_save()

    async def on_statistics_data(self, payload: str) -> None:
        """Handle statistics data updates (dp_124)."""
        _LOGGER.debug("Raw statistics data payload: %s", payload)
        try:
            data = json.loads(payload)
            self._statistics_data = data
            _LOGGER.debug("Statistics data updated: %s", data)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_124: %s", payload)

    async def on_base_station_time(self, payload: str) -> None:
        """Handle base station time updates (dp_125)."""
        _LOGGER.debug("Raw base station time payload: %s", payload)
        try:
            data = json.loads(payload)
            self._base_station_time = data
            self._note_counter_sample("base_station", data)
            _LOGGER.debug("Base station time updated: %s", data)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_125: %s", payload)
            return
        self._confirm_counter_reset(125, data)
        if self.basic_data.entry_id is not None:
            async_sync_base_station_maintenance_issue(
                self.hass, self.basic_data.entry_id, data
            )

    async def on_blade_time(self, payload: str) -> None:
        """Handle blade time updates (dp_126)."""
        _LOGGER.debug("Raw blade time payload: %s", payload)
        try:
            data = json.loads(payload)
            self._blade_time = data
            self._note_counter_sample("blade", data)
            _LOGGER.debug("Blade time updated: %s", data)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_126: %s", payload)
            return
        self._confirm_counter_reset(126, data)
        if self.basic_data.entry_id is not None:
            async_sync_blade_maintenance_issue(
                self.hass, self.basic_data.entry_id, data
            )

    async def on_schedule_data(self, payload: str) -> None:
        """Handle schedule data updates (dp_138)."""
        _LOGGER.debug("Raw schedule data payload: %s", payload)
        try:
            data = json.loads(payload)
            self._schedule_data = data
            _LOGGER.debug("Schedule data updated: %s", data)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_138: %s", payload)

    async def on_battery_level(self, payload: str) -> None:
        """Handle battery level updates (dp_8, battery percentage)."""
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_8: %s", payload)
            return
        value = data.get("int_value")
        if isinstance(value, int) and not isinstance(value, bool):
            self._battery_level = value
            self._observe_battery_health()
            self._observe_mission_preflight()

    async def on_device_info(self, payload: str) -> None:
        """Handle device/network info updates (dp_102).

        Carries the real firmware version the TerraMow app shows (``version``),
        plus serial/network identifiers. The version is surfaced to Home
        Assistant and the serial (``sn``) is adopted as the stable device
        identity; everything else stays private (and the serial is redacted
        from diagnostics exports).
        """
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_102: %s", payload)
            return
        if isinstance(data, dict):
            self._robot_info = data
            version = data.get("version")
            if isinstance(version, str) and version:
                self._dispatch(self._async_update_device_sw_version, version)
            serial = data.get("sn")
            if isinstance(serial, str) and serial:
                self._dispatch(self._async_adopt_serial, serial)

    async def on_component_versions(self, payload: str) -> None:
        """Handle per-component firmware version updates (dp_129)."""
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_129: %s", payload)
            return
        if isinstance(data, dict):
            self._component_versions = data

    async def on_active_error_code(self, payload: str) -> None:
        """Handle the latest-error code (dp_115, undocumented).

        Community-confirmed twice on an S1200 (issue #171): dp_115 carries the
        newest dp_116 ``error_list`` entry's ``code`` alone, arriving in the
        same instant — the exact mirror relationship dp_114 has to the dp_123
        event log. Kept for diagnostics; fault surfacing itself stays on the
        richer dp_116 list.
        """
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_115: %s", payload)
            return
        if isinstance(data, dict):
            value = data.get("int_value")
            if isinstance(value, int) and not isinstance(value, bool):
                self._active_error_code = value

    async def on_error_list(self, payload: str) -> None:
        """Handle the active-error list (dp_116, undocumented).

        Payload observed as ``{"error_list": [{"code": int, "time": str}]}``
        (community-confirmed on an S1200, issue #171 — same entry shape as the
        dp_123 event log). Parsed defensively; empty on the reference device.
        """
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_116: %s", payload)
            return
        if isinstance(data, dict):
            # The firmware serialises protobuf to JSON, which omits an empty
            # repeated field: a bare ``{}`` is an explicit "no active faults"
            # report (vendor fix for issue #34). Any other object lacking the
            # key is not a list report and is ignored.
            errors = data.get("error_list", [] if not data else None)
            if isinstance(errors, list):
                first_snapshot = self._fault_snapshot_codes is None
                self._fault_snapshot_codes = frozenset(_error_codes(errors))
                changed = errors != self._error_list
                self._record_fault_hotspots(errors)
                if changed and errors:
                    self._record_passage_fault()
                self._error_list = errors
                # dp_116 does not flow through on_mission_status, so notify the
                # mower / event entities here too: a fault that shows up only in
                # the error list (issue #171) must surface the moment it arrives,
                # not wait for the next dp_107 push. The connection's first
                # snapshot notifies even when unchanged: it completes the
                # picture the event entity waits for before comparing.
                if changed or first_snapshot:
                    self._notify_state_listeners()

    async def on_event_data(self, payload: str) -> None:
        """Handle the event log (dp_123, undocumented).

        Payload observed as ``{"event_list": [{"code": int, "time": str}]}``.
        """
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_123: %s", payload)
            return
        if isinstance(data, dict):
            events = data.get("event_list")
            if isinstance(events, list):
                self._event_list = events

    async def on_cellular_info(self, payload: str) -> None:
        """Handle cellular/4G modem info (dp_135, undocumented).

        Observed as ``{"is_enabled":bool,"RSRP":int,"RSRQ":int,"type":str,…}``.
        Only present on models with a cellular modem; parsed defensively.
        """
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_135: %s", payload)
            return
        if isinstance(data, dict):
            self._cellular_info = data

    async def on_environment_info(self, payload: str) -> None:
        """Handle environment/status info (dp_152, undocumented).

        Observed as ``{"is_defogger_heating":bool,"is_illuminate_light_on":bool,
        "sunrise":{"hour":int,"minute":int},"sunset":{…},
        "is_not_in_daylight_period":bool,"manual_mapping":{…}}``.
        """
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_152: %s", payload)
            return
        if isinstance(data, dict):
            self._environment_info = data

    async def on_weather_info(self, payload: str) -> None:
        """Handle the extreme-weather warning (dp_157, undocumented).

        Observed as ``{"has_extream_weather":bool,"extream_weather_info_url":str}``
        (note the device's spelling of "extream").
        """
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_157: %s", payload)
            return
        if isinstance(data, dict):
            self._weather_info = data

    async def on_full_schedule(self, payload: str) -> None:
        """Handle the full weekly schedule (dp_122, undocumented).

        Only ``SCHEDULE_CMD_TYPE_GET`` responses carry a ``schedule_list``; the
        SET/ADD/MODIFY/DELETE replies do not, so only a payload that actually
        contains a schedule list updates the cache. The device does not push
        this on its own — it is requested via ``_request_full_schedule``.
        """
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_122: %s", payload)
            return
        if isinstance(data, dict):
            schedule_list = data.get("schedule_list")
            if isinstance(schedule_list, dict):
                self._full_schedule = schedule_list
                self._full_schedule_received = True
            elif (
                data.get("cmd_type") in SCHEDULE_REFRESH_CMDS
                and data.get("code", 0) == 0
                and data.get("seq") not in self._schedule_own_seqs
            ):
                # Another client (the app) changed a schedule switch or slot;
                # the reply carries no state, so read the list again.
                self._request_full_schedule()

    # ------------------------------------------------------------------
    # Schedule switches (dp_122 SET_GLOBAL_DISABLED / SET_DISABLED_WEEK_DAYS)
    #
    # Vendor-documented ("Schedule Control" in docs/en/developers/
    # data_point.md); available once a valid schedule list was read. Each
    # change waits for its own dp_122 reply (matched by seq + cmd_type) and
    # is then confirmed by a fresh GET: a successful SET reply carries no
    # state, so the switches only ever show what the device reports.
    # ------------------------------------------------------------------

    @property
    def schedule_switch_supported(self) -> bool:
        """Whether a valid dp_122 schedule list has been read.

        The vendor protocol defines the switches for schedule module
        version 2+, but the reported dp_127 version is explicitly *not* an
        availability gate: a successful GET establishes readable state, and
        every write is still confirmed by its own reply plus a fresh GET.
        """
        return self._full_schedule_received

    @property
    def schedule_editable(self) -> bool:
        """Whether global time-slot items can be edited (calendar CRUD).

        Requires a valid schedule list in time-slot mode (the protobuf
        default when ``schedule_mode`` is omitted); frequency mode is out of
        scope and is never switched automatically.
        """
        mode = self._full_schedule.get("schedule_mode", SCHEDULE_MODE_TIME_SLOT)
        return self._full_schedule_received and mode == SCHEDULE_MODE_TIME_SLOT

    @property
    def schedule_enabled(self) -> bool | None:
        """Master schedule switch from the last dp_122 GET reply.

        Raw mirror of ``schedule_list.global_disabled`` (inverted); protobuf
        JSON omits a false value, so a missing field means enabled. None
        until a schedule list has been read.
        """
        if not self._full_schedule_received:
            return None
        disabled = self._full_schedule.get("global_disabled", False)
        return not disabled if isinstance(disabled, bool) else None

    def _schedule_disabled_week_days(self) -> frozenset[str] | None:
        """``schedule_list.disabled_week_days``, or None when unknown/invalid."""
        if not self._full_schedule_received:
            return None
        raw = self._full_schedule.get("disabled_week_days", [])
        valid = set(WEEKDAY_TO_DEVICE.values())
        if isinstance(raw, list) and all(day in valid for day in raw):
            return frozenset(raw)
        return None

    @property
    def schedule_weekdays_configurable(self) -> bool:
        """Whether the per-weekday switches apply to the reported schedule.

        Only time-slot schedules use the disabled-weekday list; frequency
        schedules ignore it, so the weekday switches are offered only in
        time-slot mode (the protobuf default when ``schedule_mode`` is
        omitted) with a valid disabled-weekday list.
        """
        mode = self._full_schedule.get("schedule_mode", SCHEDULE_MODE_TIME_SLOT)
        return (
            mode == SCHEDULE_MODE_TIME_SLOT
            and self._schedule_disabled_week_days() is not None
        )

    def schedule_weekday_enabled(self, week_day: str) -> bool | None:
        """Whether time-slot schedules may run on ``week_day`` (device enum).

        A day absent from ``disabled_week_days`` is enabled; None while the
        list is unknown (an unread list is not "all enabled").
        """
        disabled = self._schedule_disabled_week_days()
        return None if disabled is None else week_day not in disabled

    async def _async_schedule_command(
        self,
        cmd_type: str,
        params: dict[str, Any] | None = None,
        timeout_key: str = "schedule_switch_unconfirmed",
    ) -> dict[str, Any]:
        """Send one dp_122 request and wait for its own reply.

        The reply is matched by ``seq`` and ``cmd_type`` (GET's zero-valued
        ``cmd_type`` may be omitted). A missing reply or a non-zero ``code``
        raises ``HomeAssistantError``.
        """
        # The schedule protocol uses an int32 seq; the shared counter is uint32.
        seq = (self.get_cmd_seq() & 0x7FFFFFFF) or 1
        future: asyncio.Future[dict[str, Any]] = self.hass.loop.create_future()

        async def _on_reply(payload: str) -> None:
            if future.done():
                return
            try:
                data = json.loads(payload)
            except json.JSONDecodeError:
                return
            if (
                isinstance(data, dict)
                and data.get("seq") == seq
                and data.get("cmd_type", SCHEDULE_CMD_GET) == cmd_type
            ):
                future.set_result(data)

        unsub = self.register_callback(SCHEDULE_DP, _on_reply)
        self._schedule_own_seqs.add(seq)
        try:
            self.publish_data_point(
                SCHEDULE_DP, {"cmd_type": cmd_type, "seq": seq, **(params or {})}
            )
            try:
                reply = await asyncio.wait_for(future, COMMAND_REPLY_TIMEOUT)
            except TimeoutError as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key=timeout_key,
                ) from err
        finally:
            unsub()
            self._schedule_own_seqs.discard(seq)
        code = reply.get("code", 0)
        if code != 0:
            _LOGGER.warning(
                "Device rejected %s seq=%s with code=%s", cmd_type, seq, code
            )
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_rejected",
                translation_placeholders={"code": str(code)},
            )
        return reply

    async def _async_schedule_switch(
        self, cmd_type: str, params: dict[str, Any]
    ) -> None:
        """Send a schedule SET, then always re-read the list.

        The GET also runs when the SET failed: a SET whose reply was lost may
        still have applied, so the cached list is refreshed either way.
        """
        if not self.schedule_switch_supported:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="schedule_unavailable",
            )
        self._ensure_command_allowed()
        async with self._schedule_switch_lock:
            try:
                await self._async_schedule_command(cmd_type, params)
            finally:
                await self._async_schedule_command(SCHEDULE_CMD_GET)

    async def async_set_schedule_enabled(self, enabled: bool) -> None:
        """Enable or pause all schedules (``global_disabled``), device-confirmed.

        Pausing keeps the schedules and does not dock a job already running.
        """
        await self._async_schedule_switch(
            SCHEDULE_CMD_SET_GLOBAL_DISABLED,
            {"set_global_disabled_param": {"global_disabled": not enabled}},
        )
        if self.schedule_enabled is not enabled:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="schedule_switch_unconfirmed",
            )

    async def async_set_schedule_weekday_enabled(
        self, week_day: str, enabled: bool
    ) -> None:
        """Allow or block time-slot schedules on one weekday (device enum)."""
        if not self.schedule_weekdays_configurable:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="schedule_weekday_unavailable",
            )
        await self._async_schedule_switch(
            SCHEDULE_CMD_SET_DISABLED_WEEK_DAYS,
            {
                "set_disabled_week_days_param": {
                    "week_day": week_day,
                    "disabled": not enabled,
                }
            },
        )
        if self.schedule_weekday_enabled(week_day) is not enabled:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="schedule_switch_unconfirmed",
            )

    @staticmethod
    def build_schedule_item(
        week_days: list[str],
        start_hour: int,
        start_minute: int,
        end_hour: int,
        end_minute: int,
        disabled: bool | None = False,
        run_once: bool = False,
    ) -> dict[str, Any]:
        """Build a global time-slot schedule (``SCHEDULE_TYPE_GLOBAL_V2``).

        ``run_once`` exists only from schedule module v3, so a false value is
        omitted (the vendor protocol omits unused optional fields on new
        weekly schedules). ``disabled=None`` omits the flag so a MODIFY keeps
        the item's current value.
        """
        basic_config: dict[str, Any] = {
            "week_days": list(week_days),
            "start_time": {"hour": start_hour, "minute": start_minute},
            "end_time": {"hour": end_hour, "minute": end_minute},
        }
        if disabled is not None:
            basic_config["disabled"] = disabled
        if run_once:
            basic_config["run_once"] = True
        return {
            "schedule_type": SCHEDULE_TYPE_GLOBAL_V2,
            "global_schedule_v2": {"basic_config": basic_config},
        }

    @staticmethod
    def _schedule_config(item: Any) -> dict[str, Any] | None:
        """Extract the basic_config of a schedule item, if any."""
        if not isinstance(item, dict):
            return None
        schedule_v2 = item.get("global_schedule_v2")
        config = (
            schedule_v2.get("basic_config") if isinstance(schedule_v2, dict) else None
        )
        return config if isinstance(config, dict) else None

    @classmethod
    def _schedule_items_match(cls, item_a: Any, item_b: Any) -> bool:
        """Whether two items describe the same slot (omitted defaults normalized).

        Weekdays compare as a set; omitted protobuf zero values (hour/minute
        0, false booleans) equal their explicit defaults.
        """
        config_a = cls._schedule_config(item_a)
        config_b = cls._schedule_config(item_b)
        if config_a is None or config_b is None:
            return False

        def _norm(config: dict[str, Any]) -> tuple[Any, ...]:
            start = config.get("start_time") or {}
            end = config.get("end_time") or {}
            return (
                frozenset(config.get("week_days") or []),
                start.get("hour", 0),
                start.get("minute", 0),
                end.get("hour", 0),
                end.get("minute", 0),
                bool(config.get("disabled")),
                bool(config.get("run_once")),
            )

        return _norm(config_a) == _norm(config_b)

    # ------------------------------------------------------------------
    # Schedule editing (dp_122 ADD / MODIFY / DELETE)
    #
    # Vendor-documented (see "Schedule Control" in docs/en/developers/
    # data_point.md): ``add_param`` and ``modify_param`` carry
    # ``schedule_type`` plus its ``global_schedule_v2`` object (MODIFY adds
    # the existing ``id``), ``delete_param`` only the id. The device's own
    # dp_122 reply (seq + cmd_type) confirms processing but never carries
    # the assigned id, so every edit holds the schedule lock and runs
    # baseline GET -> edit -> verification GET; only a readback showing
    # exactly the intended result is a confirmed save. A failed edit is
    # never retried or rolled back; it requests a fresh GET so the cache
    # shows what the device really holds.
    # ------------------------------------------------------------------

    async def _async_read_schedule_items(self) -> dict[int, dict[str, Any]]:
        """GET the schedule list and index its items by device id.

        Protobuf omits a zero id, so a missing ``id`` is item 0. A reply
        without a well-formed item list cannot confirm anything and raises.
        """
        reply = await self._async_schedule_command(
            SCHEDULE_CMD_GET, timeout_key="schedule_edit_unconfirmed"
        )
        schedule_list = reply.get("schedule_list")
        items = (
            schedule_list.get("items", []) if isinstance(schedule_list, dict) else None
        )
        indexed: dict[int, dict[str, Any]] = {}
        if isinstance(items, list):
            for entry in items:
                item_id = entry.get("id", 0) if isinstance(entry, dict) else None
                if type(item_id) is not int or item_id in indexed:
                    break
                indexed[item_id] = entry
            else:
                return indexed
        raise self._schedule_edit_unconfirmed()

    async def _async_schedule_edit(
        self, cmd_type: str, params: dict[str, Any]
    ) -> dict[int, dict[str, Any]]:
        """Send one edit (lock already held) and return the verification GET."""
        try:
            await self._async_schedule_command(
                cmd_type, params, timeout_key="schedule_edit_unconfirmed"
            )
        except HomeAssistantError:
            # A lost reply can follow a successful write: refresh the cache
            # so the calendar shows the device's actual state.
            self._request_full_schedule()
            raise
        return await self._async_read_schedule_items()

    @staticmethod
    def _schedule_edit_unconfirmed() -> HomeAssistantError:
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="schedule_edit_unconfirmed",
        )

    async def _async_existing_item(self, item_id: int) -> dict[str, Any]:
        """Baseline GET; return item ``item_id`` or raise when it is unknown."""
        existing = (await self._async_read_schedule_items()).get(item_id)
        if existing is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="schedule_item_not_found",
                translation_placeholders={"item_id": str(item_id)},
            )
        return existing

    async def async_add_schedule(self, item: dict[str, Any]) -> int:
        """Add a global time-slot item; return its device-assigned id.

        The ADD reply carries no id, so the id is the single new one in the
        verification GET, which must also match the requested content. Zero
        or several new ids (a concurrent edit) are reported as unconfirmed
        rather than guessed.
        """
        self._ensure_command_allowed()
        async with self._schedule_switch_lock:
            before = await self._async_read_schedule_items()
            after = await self._async_schedule_edit(
                SCHEDULE_CMD_ADD,
                {
                    "add_param": {
                        "schedule_type": item["schedule_type"],
                        "global_schedule_v2": item["global_schedule_v2"],
                    }
                },
            )
        new_ids = [item_id for item_id in after if item_id not in before]
        if len(new_ids) != 1 or not self._schedule_items_match(after[new_ids[0]], item):
            raise self._schedule_edit_unconfirmed()
        _LOGGER.debug("Schedule ADD confirmed (item id %s)", new_ids[0])
        return new_ids[0]

    async def async_modify_schedule(self, item_id: int, item: dict[str, Any]) -> None:
        """Replace a global time-slot item's settings, keeping unknown fields.

        MODIFY sends the complete replacement: the item's current
        ``global_schedule_v2`` (including fields this integration does not
        manage, e.g. ``repeat_until_end_time``) overlaid with ``item``'s
        ``basic_config``. Confirmed only when the same id and type read back
        with the intended content.
        """
        self._ensure_command_allowed()
        async with self._schedule_switch_lock:
            existing = await self._async_existing_item(item_id)
            if existing.get("schedule_type") != SCHEDULE_TYPE_GLOBAL_V2:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="schedule_item_not_editable",
                    translation_placeholders={"item_id": str(item_id)},
                )
            schedule_v2 = copy.deepcopy(existing.get("global_schedule_v2") or {})
            basic_config = schedule_v2.setdefault("basic_config", {})
            new_config = item["global_schedule_v2"]["basic_config"]
            basic_config.update(new_config)
            run_once = bool(new_config.get("run_once"))
            if run_once or "run_once" in basic_config:
                basic_config["run_once"] = run_once
            replacement = {
                "schedule_type": SCHEDULE_TYPE_GLOBAL_V2,
                "global_schedule_v2": schedule_v2,
            }
            after = await self._async_schedule_edit(
                SCHEDULE_CMD_MODIFY, {"modify_param": {"id": item_id, **replacement}}
            )
        updated = after.get(item_id)
        if (
            updated is None
            or updated.get("schedule_type") != SCHEDULE_TYPE_GLOBAL_V2
            or not self._schedule_items_match(updated, replacement)
        ):
            raise self._schedule_edit_unconfirmed()

    async def async_delete_schedule(self, item_id: int) -> None:
        """Delete a schedule item by id; confirmed once it reads back absent."""
        self._ensure_command_allowed()
        async with self._schedule_switch_lock:
            await self._async_existing_item(item_id)
            after = await self._async_schedule_edit(
                SCHEDULE_CMD_DELETE, {"delete_param": {"id": item_id}}
            )
        if item_id in after:
            raise self._schedule_edit_unconfirmed()

    async def on_state_flag_134(self, payload: str) -> None:
        """Handle the undecoded binary flag (dp_134, undocumented).

        Observed as ``{"enum_value":0|1}`` toggling during operation. The
        meaning is unknown; the raw payload is cached so a diagnostic binary
        sensor can surface it for decoding.
        """
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_134: %s", payload)
            return
        if isinstance(data, dict):
            self._state_flag_134 = data

    async def on_map_save_progress(self, payload: str) -> None:
        """Handle the map-save / upload progress (dp_118, undocumented).

        Observed as ``{"int_value":0..100}`` ramping while the device saves the
        map after a mow (``SUB_MISSION_SAVING_MAP`` / "map is being saved"). The
        raw payload is cached so a progress sensor can surface it.
        """
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_118: %s", payload)
            return
        if isinstance(data, dict):
            self._map_save_progress = data

    async def on_wifi_signal(self, payload: str) -> None:
        """Handle the Wi-Fi signal strength (dp_109, undocumented).

        Observed as ``{"int_value": 0..100}``: the strength of the mower's own
        Wi-Fi link as a percentage (~= 2 * (RSSI dBm + 100)). Identified
        empirically -- pinned at 98 right next to an access point, a noisy
        52-68 on the lawn through a wall, and correlated with neither GNSS
        visibility (98 inside a concrete cellar) nor the battery level.
        """
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_109: %s", payload)
            return
        if isinstance(data, dict):
            value = data.get("int_value")
            if isinstance(value, int) and not isinstance(value, bool):
                self._wifi_signal = value

    async def on_operating_modes(self, payload: str) -> None:
        """Handle the operating-mode triple (dp_154, undocumented).

        Observed as ``{"move_mode":str,"map_mode":str,"mow_mode":str}``.
        """
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_154: %s", payload)
            return
        if isinstance(data, dict):
            self._operating_modes = data

    async def on_advanced_settings(self, payload: str) -> None:
        """Handle the advanced settings block (dp_150, undocumented).

        Observed as nested ``{"enable_cliff_detection":{"value":bool},
        "rain_sensor_threshold":{"upper_limit":int},"after_rain_stop_setting":{…},
        …}``. Surfaced read-only; parsed defensively.
        """
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_150: %s", payload)
            return
        if isinstance(data, dict):
            self._advanced_settings = data

    async def on_battery_status(self, payload: str) -> None:
        """Handle battery status updates (dp_108)."""
        _LOGGER.debug("Raw battery status payload: %s", payload)
        try:
            data = json.loads(payload)
            self._battery_status = data
            self._observe_battery_health()
            self._observe_mission_preflight()
            _LOGGER.debug("Battery status updated: %s", data)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_108: %s", payload)

    async def on_mission_status(self, payload: str) -> None:
        """Handle mission status updates."""
        _LOGGER.debug("Raw mission status payload: %s", payload)
        try:
            data = json.loads(payload)
            _LOGGER.debug("Received mission status: %s", data)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload: %s", payload)
            return

        # Preserve the raw payload so that downstream entities can read fields
        # like has_error / back_to_station_reason without enum conversion.
        self._task_status = dict(data)
        self._mission_status_reported = True

        # Define a mapping from field names to enum classes
        enum_mapping = {
            "mission": Mission,
            "sub_mission": SubMission,
            "state": MissionState,
            "power_mode": PowerMode,
            "back_to_station_reason": BackToStationReason,
        }

        # Capture raw fields before enum conversion mutates the dict
        if "is_robot_navi_located" in data:
            self._is_robot_navi_located = data.get("is_robot_navi_located")
        if "is_upgrading" in data:
            upgrading = data.get("is_upgrading")
            if upgrading is True and self._upgrading_since is None:
                self._upgrading_since = time.monotonic()
            elif upgrading is not True:
                self._upgrading_since = None
            self._is_upgrading = upgrading
        if "power_mode" in data:
            self._power_mode = data.get("power_mode")

        # Convert enum strings to enum members
        for key, enum_class in enum_mapping.items():
            if key in data:
                old_value = data[key]
                try:
                    data[key] = enum_class(data[key])
                    _LOGGER.debug("Converted %s: %s -> %s", key, old_value, data[key])
                except (ValueError, KeyError) as e:
                    _LOGGER.error(
                        "Invalid value for %s: %s (error: %s)", key, data[key], e
                    )
                    # Unknown value (e.g. newer firmware): drop the key so the
                    # .get(...) fallbacks below keep the previous known state
                    # instead of clobbering it with None.
                    del data[key]

        # Store old values for logging
        old_mission = self.mission
        old_sub_mission = self.sub_mission
        old_mission_state = self.mission_state

        self.mission = data.get("mission", self.mission)
        self.sub_mission = data.get("sub_mission", self.sub_mission)
        self.mission_state = data.get("state", self.mission_state)

        # Track the map-save episode so the display can decay back to idle once
        # the save finishes (issue #142). Stamp the start when SAVING_MAP is
        # first entered and drop any stale progress from a previous save so it
        # can't be mistaken for this one's completion; clear it on the way out.
        if self.sub_mission == SubMission.SUB_MISSION_SAVING_MAP:
            if old_sub_mission != SubMission.SUB_MISSION_SAVING_MAP:
                self._map_save_started_at = time.monotonic()
                self._map_save_progress = {}
        else:
            self._map_save_started_at = None

        # Track the active mow session for the session-level "active job" view so
        # it survives a mid-session dock, where the firmware resets the raw
        # mission to IDLE even though the lawn isn't finished (follow-up #142).
        # COMPLETE/ABORT are checked before MOW_MISSIONS so a "GLOBAL_CLEAN +
        # COMPLETE" frame clears the latch instead of re-latching it.
        if self.mission_state in (
            MissionState.MISSION_STATE_COMPLETE,
            MissionState.MISSION_STATE_ABORT,
        ):
            if self._active_mow_mission is not None:
                # Remember how the session ended for the session sensors'
                # snap/reset behaviour (issues #204/#207).
                self._session_outcome = (
                    "completed"
                    if self.mission_state == MissionState.MISSION_STATE_COMPLETE
                    else "aborted"
                )
                # Snapshot the finished session before the device clears its
                # counters and the next session resets the coverage.
                self._capture_mow_report(self._session_outcome)
            self._active_mow_mission = None
            self._active_mow_idle_since = None
            # Fold the final leg into the cycle coverage before the device
            # clears the realtime path; a COMPLETE marks the cycle done so
            # the coverage resets when the next session starts (issue #202).
            self._harvest_current_path_into_coverage()
            # Stack this cycle into the season counts before the next session
            # clears the coverage it was built from.
            self._harvest_cycle_into_mow_counts()
            self._coverage_cycle_done = (
                self.mission_state == MissionState.MISSION_STATE_COMPLETE
            )
            if self._session_path_segments:
                # The session is over: drop its archived track (issue #214),
                # matching the device clearing the realtime path at session end.
                self._session_path_segments = []
            # The realtime path still caches this job's final leg, and the
            # firmware may keep serving it until the next job replaces it.
            # That replacement must not archive it into the next session
            # (issue #326: the previous job's mowed area stayed on the map).
            self._finished_session_path = self._path_data
            self._schedule_session_path_save()
        elif self.mission in MOW_MISSIONS:
            if self._coverage_cycle_done:
                # The previous cycle completed and a new one starts: the old
                # coverage must not shade the fresh cycle (issue #202).
                #
                # "Completed" alone is not enough to decide that, though. The
                # firmware reports MISSION_STATE_COMPLETE when it docks for the
                # night on an unfinished lawn — seen at 85.8 % progress — and
                # then resumes the *same* job the next morning, counting on
                # from where it stopped. Clearing on the completion flag alone
                # therefore wiped everything mowed the day before as soon as
                # the mower carried on (issue #214).
                #
                # The device's own session counters settle it: a genuinely new
                # job starts them at zero, a resumed one carries them over. So
                # only clear when they are not carrying anything.
                if not self._work_counters_positive(
                    self._current_work_data
                    if isinstance(self._current_work_data, dict)
                    else {}
                ):
                    self._coverage_segments = []
                    self._schedule_session_path_save()
                # Either way the cycle is running again.
                self._coverage_cycle_done = False
            if (
                self.active_mission == Mission.MISSION_IDLE
                and not self._work_session_open()
            ):
                # A mow frame with no latched session and no open work
                # counters: a genuinely fresh session is starting. Whatever
                # the path cache holds was mowed before it and must not be
                # archived into this session (issue #326); archived segments
                # lingering from before (the COMPLETE frame was missed or the
                # latch expired) must not bleed into it either. When the
                # counters DO show an open job this is a restart into a
                # running session instead, and the segments just adopted from
                # the store (#239) have to survive this first mow frame.
                self._finished_session_path = self._path_data
                if self._session_path_segments:
                    self._session_path_segments = []
                    self._schedule_session_path_save()
            # A session is running (fresh or resumed): no outcome yet.
            self._session_outcome = None
            self._active_mow_mission = self.mission
            self._active_mow_idle_since = None
        elif self.mission == Mission.MISSION_IDLE:
            if (
                self._active_mow_mission is not None
                and self._active_mow_idle_since is None
            ):
                self._active_mow_idle_since = time.monotonic()
        # else: a recharge or other non-idle mid-session interruption — keep the
        # latch so the job still shows through it.

        _LOGGER.debug(
            "Mission state updated: mission=%s->%s, sub_mission=%s->%s, state=%s->%s, has_error=%s, back_to_station_reason=%s",
            old_mission,
            self.mission,
            old_sub_mission,
            self.sub_mission,
            old_mission_state,
            self.mission_state,
            self.has_error,
            self.back_to_station_reason,
        )

        self._observe_battery_health()
        self._notify_state_listeners()
        self._observe_mission_preflight()

    def _preflight_charger_connected(self) -> bool:
        """Return the charger state exactly as dp_108 reports it."""
        return self._battery_status.get("charger_connected") is True

    def _observe_mission_preflight(self) -> None:
        """Update an integration-started selective job from current raw state."""
        active = self._mission_preflight.active
        ids = active.get("region_ids") if active is not None else None
        geometry = (
            zone_geometry_signature(self._map_data, ids)
            if isinstance(ids, list)
            else None
        )
        before = len(self._mission_preflight.records)
        self._mission_preflight.observe(
            battery_level=self._battery_level,
            charger_connected=self._preflight_charger_connected(),
            completed=self.mission_state == MissionState.MISSION_STATE_COMPLETE,
            aborted=self.mission_state == MissionState.MISSION_STATE_ABORT,
            work=self._current_work_data,
            map_id=self._map_data.get("id"),
            geometry=geometry,
            settings=self._global_params,
            now=dt_util.utcnow().timestamp(),
        )
        if len(self._mission_preflight.records) != before:
            self._schedule_preflight_save()

    def _get_preflight_store(self) -> Store[dict[str, Any]]:
        """Lazily create the completed-preflight-observation store."""
        if self._preflight_store is None:
            self._preflight_store = Store(
                self.hass,
                PREFLIGHT_STORE_VERSION,
                f"terramow.mission_preflight_{self.host}",
            )
        return self._preflight_store

    def _schedule_preflight_save(self) -> None:
        """Persist completed aggregate observations only."""
        self._get_preflight_store().async_delay_save(
            self._mission_preflight.dump, PREFLIGHT_SAVE_DELAY
        )

    async def async_restore_mission_preflight(self) -> None:
        """Restore completed observations, pending live-map revalidation."""
        try:
            data = await self._get_preflight_store().async_load()
        except Exception as err:
            _LOGGER.warning("Could not load mission-preflight history: %s", err)
            return
        self._mission_preflight.restore(data, dt_util.utcnow().timestamp())

    def _observe_battery_health(self) -> None:
        """Coalesce current dp_8/107/108/113 state into aggregate windows."""
        before = self._battery_health.dump()
        status = self._battery_status
        charger_connected = (
            status.get("charger_connected") is True
            or status.get("state") == "BATTERY_STATE_CHARGING"
        )
        self._battery_health.observe(
            level=self._battery_level,
            charger_connected=charger_connected,
            is_mowing=self.mission in MOW_MISSIONS,
            work=self._current_work_data,
            map_id=self._map_data.get("id"),
            settings=self._global_params,
            now=dt_util.utcnow().timestamp(),
        )
        if self._battery_health.dump() != before:
            self._schedule_battery_health_save()

    def _get_battery_health_store(self) -> Store[dict[str, Any]]:
        """Lazily create the aggregate battery-health store."""
        if self._battery_health_store is None:
            self._battery_health_store = Store(
                self.hass,
                BATTERY_HEALTH_STORE_VERSION,
                f"terramow.battery_health_{self.host}",
            )
        return self._battery_health_store

    def _schedule_battery_health_save(self) -> None:
        """Persist aggregate windows only when they change."""
        self._get_battery_health_store().async_delay_save(
            self._battery_health.dump, BATTERY_HEALTH_SAVE_DELAY
        )

    async def async_restore_battery_health(self) -> None:
        """Restore bounded battery-health aggregates, marked as restored."""
        try:
            data = await self._get_battery_health_store().async_load()
        except Exception as err:
            _LOGGER.warning("Could not load persisted battery health: %s", err)
            return
        self._battery_health.restore(data, dt_util.utcnow().timestamp())

    async def async_reset_battery_health(self) -> None:
        """Clear the learned baseline after battery replacement or service."""
        self._battery_health.reset()
        await self._get_battery_health_store().async_save(self._battery_health.dump())

    async def on_command_ack(self, payload: str) -> None:
        """Handle a dp_119 command acknowledgement.

        The device echoes a command's ``seq`` with ``code`` 0 (OK) or an
        error code. Confirmed commands (``async_publish_with_ack``) wait on
        a parked future; anything else is bookkeeping — rejected
        fire-and-forget commands are surfaced as a warning so failures are
        at least visible in the log.
        """
        try:
            data = json.loads(payload)
            seq = int(data.get("seq", -1))
            code = int(data.get("code", 0))
        except (json.JSONDecodeError, TypeError, ValueError):
            _LOGGER.warning("Invalid dp_119 command ack payload: %s", payload[:200])
            return
        self._resolve_ack(COMMAND_ACK_DP, seq, code)

    async def on_command_reply(self, payload: str, *, dp_id: int) -> None:
        """Handle a control command's reply on its own data point.

        dp_103/105/106 answer each command published on their ``/app``
        topic with ``{seq, ret}`` on the ``/robot`` topic — unlike dp_119,
        this covers commands sent over local MQTT. A missing ``ret`` is the
        protobuf JSON default and means accepted. Payloads without an
        integer ``seq`` are not command replies and are ignored.
        """
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.debug("Non-JSON payload on dp_%s: %s", dp_id, payload[:200])
            return
        if not isinstance(data, dict):
            return
        seq = data.get("seq")
        ret = data.get("ret", 0)
        if type(seq) is not int or type(ret) is not int:
            return
        self._resolve_ack(dp_id, seq, ret)

    async def on_map_edit_reply(self, payload: str) -> None:
        """Handle a dp_120 map edit reply (``{seq, code}``).

        Unlike the control replies the result is in ``code``, not ``ret``; a
        missing ``code`` is the protobuf JSON default and means success. A
        payload without an integer ``seq`` never resolves a request.
        """
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.debug("Non-JSON payload on dp_%s: %s", MAP_EDIT_DP, payload[:200])
            return
        if not isinstance(data, dict):
            return
        seq = data.get("seq")
        code = data.get("code", 0)
        if type(seq) is not int or type(code) is not int:
            return
        self._resolve_ack(MAP_EDIT_DP, seq, code)

    async def async_map_edit(
        self, command: str, param_field: str, param: dict[str, Any]
    ) -> None:
        """Send a dp_120 map edit for the current map and wait for its reply.

        The request is bound to the current map's ``id`` at send time, so a
        map switch cannot redirect it. Only ``code`` 0 counts as success; a
        timeout or a disconnect does not confirm the edit, and code 203 (map
        data not sent) may already have applied it. The reply carries no copy
        of the setting -- entity state keeps reading the map's ``mow_param``,
        which the device reports in its next map snapshot.
        """
        map_id = self._map_info.get("id")
        if type(map_id) is not int:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="map_edit_no_map"
            )
        data = {
            "seq": self.get_cmd_seq(),
            "map_id": map_id,
            "command": command,
            param_field: param,
        }
        _LOGGER.info("Map edit %s on map %s: %s", command, map_id, param)
        code = await self._async_wait_ack(MAP_EDIT_DP, data, COMMAND_REPLY_TIMEOUT)
        if code == 0:
            return
        if code is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="map_edit_unconfirmed"
            )
        _LOGGER.warning(
            "Device rejected map edit seq=%s with code=%s", data["seq"], code
        )
        if code == MAP_EDIT_CODE_MAP_NOT_SENT:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="map_edit_map_not_sent"
            )
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="command_rejected",
            translation_placeholders={"code": str(code)},
        )

    def map_level_setting_supported(self, module: str, minimum: int) -> bool:
        """Whether dp_127 allows writing a map-level ``mow_param`` setting.

        False only when ``module.<module>`` is reported below ``minimum``
        (unsupported or legacy dp_150 interface). Firmware that does not
        report the field is treated as current (map-level) firmware.
        """
        version = self._module_version(module)
        return version is None or version >= minimum

    def _resolve_ack(self, source_dp: int, seq: int, code: int) -> None:
        """Record an ack/reply and complete the command waiting on its seq.

        Rejected fire-and-forget commands are surfaced as a warning so
        failures are at least visible in the log.
        """
        self._last_command_ack = {"dp": source_dp, "seq": seq, "code": code}
        future = self._pending_acks.pop(seq, None)
        if future is not None:
            if not future.done():
                future.set_result(code)
        elif code != 0:
            _LOGGER.warning(
                "Device rejected command seq=%s with code=%s (dp_%s)",
                seq,
                code,
                source_dp,
            )

    @property
    def last_command_ack(self) -> dict[str, Any]:
        """Get the last command ack/reply (dp_119 or same-dp, diagnostics)."""
        return self._last_command_ack

    async def _async_wait_ack(
        self, dp_id: int, data: dict[str, Any], timeout: float = COMMAND_ACK_TIMEOUT
    ) -> int | None:
        """Publish a command and return its ack code.

        The ack is either a dp_119 ``code`` or, for the control data points
        in ``COMMAND_REPLY_DPS``, the same-dp ``ret`` — whichever arrives
        first for the command's ``seq``. Returns the code (0 = OK, non-zero
        = rejected) or ``None`` when no ack arrived within the timeout.
        Never raises on rejection — callers that probe candidate formats
        need the raw code.

        Must be called from the event loop; ``data`` must carry a ``seq``.
        """
        seq = int(data["seq"])
        future: asyncio.Future[int] = self.hass.loop.create_future()
        self._pending_acks[seq] = future
        try:
            self.publish_data_point(dp_id, data)
            return await asyncio.wait_for(future, timeout)
        except TimeoutError:
            _LOGGER.debug(
                "No ack for command seq=%s within %.1fs; assuming ok",
                seq,
                timeout,
            )
            return None
        finally:
            self._pending_acks.pop(seq, None)

    async def async_publish_with_ack(
        self, dp_id: int, data: dict[str, Any], timeout: float = COMMAND_ACK_TIMEOUT
    ) -> int | None:
        """Publish a command and wait for its acknowledgement.

        Returns the ack code (0 = OK) or ``None`` when no ack arrived within
        the timeout — firmware doesn't ack every command, so a missing
        ack keeps the optimistic fire-and-forget semantics. A non-zero code
        raises a translated ``HomeAssistantError`` so service calls report
        the device's rejection instead of silently "succeeding".
        """
        code = await self._async_wait_ack(dp_id, data, timeout)
        if code is not None and code != 0:
            _LOGGER.warning(
                "Device rejected command dp_%s seq=%s with code=%s",
                dp_id,
                data["seq"],
                code,
            )
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_rejected",
                translation_placeholders={"code": str(code)},
            )
        return code

    async def on_compatibility_info(self, payload: str) -> None:
        """Handle compatibility info updates (dp_127)."""
        _LOGGER.debug("Raw compatibility info payload: %s", payload)
        try:
            data = json.loads(payload)
            _LOGGER.debug("Received version compatibility info: %s", data)

            # Perform the version compatibility check
            compatibility_status = self.basic_data.check_version_compatibility(data)
            self.basic_data.compatibility_status = compatibility_status
            self.basic_data.firmware_version = data

            # Show the firmware version on the device page. Prefer the real
            # version from dp_102 (e.g. "9.9.210"); the dp_127 compatibility
            # number ("28.3") is only a fallback until dp_102 has arrived.
            sw_version = self.firmware_version_name or self._format_firmware_version(
                data
            )
            if sw_version:
                self._dispatch(self._async_update_device_sw_version, sw_version)

            # Log the compatibility check result
            message = self.basic_data.get_compatibility_message()
            if compatibility_status == CompatibilityStatus.COMPATIBLE:
                _LOGGER.info("Version compatibility check: %s", message)
            else:
                _LOGGER.warning("Version compatibility check: %s", message)

            # If the version is incompatible, consider disabling some features or showing a warning
            if compatibility_status == CompatibilityStatus.INCOMPATIBLE:
                _LOGGER.error(
                    "Version completely incompatible, recommend checking firmware and plugin versions"
                )

            # Sync the compatibility result to a Home Assistant Repair Issue so
            # that incompatible firmware surfaces as an actionable repair card
            # rather than just a sensor.
            if self.basic_data.entry_id is not None:
                async_sync_compatibility_issue(
                    self.hass, self.basic_data.entry_id, self.basic_data
                )

        except json.JSONDecodeError:
            _LOGGER.error("Failed to parse compatibility info JSON: %s", payload)
        except Exception as e:
            _LOGGER.error("Error processing version compatibility info: %s", e)

    async def _async_mqtt_runner(self) -> None:
        """Maintain the MQTT connection with auto-reconnect.

        Runs as a background task on the event loop for the life of the
        config entry. Uses exponential backoff and throttled logging so an
        unreachable mower (asleep, docked, or after a DHCP IP change) does
        not flood the log with an ERROR every few seconds or hammer the
        network. Cancellation (unload/reload) unwinds the ``async with``,
        which sends the MQTT DISCONNECT.
        """
        consecutive_failures = 0
        while True:
            try:
                _LOGGER.info("Attempting to connect to MQTT Broker %s", self.host)
                async with aiomqtt.Client(
                    hostname=self.host,
                    port=MQTT_PORT,
                    username=MQTT_USERNAME,
                    password=self.password,
                    keepalive=60,
                    logger=_LOGGER.getChild("mqtt"),
                ) as client:
                    _LOGGER.info("Connected to MQTT Broker")
                    self._aiomqtt_client = client
                    try:
                        consecutive_failures = 0
                        await self._async_on_connected(client)
                        async for message in client.messages:
                            # Normalize to the plain topic-string/bytes shape
                            # on_mqtt_message consumes (aiomqtt's Topic
                            # wrapper does not compare equal to str).
                            self.on_mqtt_message(
                                None,
                                None,
                                _MqttMessage(str(message.topic), message.payload),
                            )
                    finally:
                        self._aiomqtt_client = None
            except Exception as e:
                consecutive_failures += 1
                # Warn once on the first failure, then drop to DEBUG to avoid flooding the log.
                if consecutive_failures == 1:
                    _LOGGER.warning(
                        "Cannot reach TerraMow MQTT broker at %s:%d (%s); "
                        "will keep retrying with backoff",
                        self.host,
                        MQTT_PORT,
                        e,
                    )
                else:
                    _LOGGER.debug(
                        "MQTT connection still failing (attempt %d): %s",
                        consecutive_failures,
                        e,
                    )
            else:
                # The message stream ended without an error (broker closed the
                # session cleanly); count it as a failure so reconnects still
                # back off instead of spinning.
                consecutive_failures += 1
                _LOGGER.debug("MQTT message stream ended; reconnecting")
            # Set the error state; a fault list from the lost connection is no
            # longer current.
            self._fault_snapshot_codes = None
            self._mission_status_reported = False
            self._set_connection_error(True)
            # The listeners were notified when the connection dropped; tell
            # them again once an expected firmware reboot outlives its grace
            # window so the mower flips to ERROR without waiting for a push.
            expected = self.is_firmware_reboot_expected
            if expected != self._reboot_expected_notified:
                self._reboot_expected_notified = expected
                self._notify_state_listeners()
            # Exponential backoff capped at MQTT_RECONNECT_MAX_DELAY.
            delay = min(
                MQTT_RECONNECT_BASE_DELAY * (2 ** (consecutive_failures - 1)),
                MQTT_RECONNECT_MAX_DELAY,
            )
            await asyncio.sleep(delay)

    async def _async_on_connected(self, client: aiomqtt.Client) -> None:
        """Subscribe to every topic of interest and prime the session.

        Runs once per (re)connection — the async equivalent of what paho's
        ``on_connect`` callback used to do.
        """
        _LOGGER.info("MQTT connected")
        # One wildcard subscription covers every data point, including ids
        # above the historical 0-200 range; the regex dispatcher in
        # on_mqtt_message already handles arbitrary ids.
        await client.subscribe("data_point/+/robot")
        # Capture app-direction writes: the vendor app's schedule
        # ADD/DELETE payloads (and their carrier data point) are
        # undocumented; recording this traffic is how the write format
        # gets reverse-engineered from real app usage. Includes echoes of
        # our own commands — those are useful reference samples.
        await client.subscribe(APP_DP_TOPIC_FILTER)
        # Full-broker discovery: field evidence shows the mower's internal
        # (BLE/cloud) commander gets dp_119 acks for commands that never
        # transit the topics above — subscribe everything and record any
        # message on a topic we do not already handle. Additional to the
        # specific subscriptions on purpose: if the broker denies "#",
        # nothing breaks; duplicate deliveries of known topics are benign.
        with contextlib.suppress(aiomqtt.MqttError):
            await client.subscribe("#")
        # Subscribe to the map info topic (for older firmware compatibility)
        await client.subscribe(MAP_INFO_TOPIC)
        _LOGGER.debug("Subscribed to %s topic", MAP_INFO_TOPIC)

        # Subscribe to map/path meta data and pose
        await client.subscribe(MAP_META_TOPIC)
        await client.subscribe(PATH_META_TOPIC)
        await client.subscribe(PATH_HISTORY_META_TOPIC)
        await client.subscribe(POSE_TOPIC)
        _LOGGER.debug(
            "Subscribed to %s/%s/%s/%s topic",
            MAP_META_TOPIC,
            PATH_META_TOPIC,
            PATH_HISTORY_META_TOPIC,
            POSE_TOPIC,
        )

        # Subscribe to the device model topic
        await client.subscribe(MODEL_NAME_TOPIC)
        _LOGGER.debug("Subscribed to %s topic", MODEL_NAME_TOPIC)

        # Proactively request version compatibility information
        self._request_compatibility_info()
        # Proactively request the full weekly schedule (dp_122 is only sent
        # in response to a GET; without this the schedule calendar is empty)
        self._request_full_schedule()

        # Wait for this connection's own dp_116 report before alarms resolve,
        # and for its own dp_107 report before the event entity compares.
        self._fault_snapshot_codes = None
        self._mission_status_reported = False
        self.connection_error = False
        self._notify_state_listeners()

    def _persist_unknown_dp(self, timestamp: float, dp_id: int, payload: str) -> None:
        """Append an undocumented-dp change to a JSONL file for offline decoding.

        Called only while debug logging is enabled. The file lives in the HA
        config dir and survives restarts (unlike the in-memory history), so
        slow-moving undocumented dps can be traced across sessions. Rotated once
        at ``UNKNOWN_DP_LOG_MAX_BYTES`` so it never grows without bound. Runs on
        the MQTT worker thread; any filesystem error is swallowed so a full or
        read-only disk can never break message handling.
        """
        path = self.hass.config.path(UNKNOWN_DP_LOG_FILE)
        try:
            if os.path.getsize(path) >= UNKNOWN_DP_LOG_MAX_BYTES:
                os.replace(path, f"{path}.1")
        except OSError:
            pass  # no file yet (first write) or unstatable — the append creates it
        try:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps({"t": timestamp, "dp": dp_id, "payload": payload}) + "\n"
                )
        except OSError as err:
            _LOGGER.debug("Failed to persist unknown-dp log: %s", err)

    def _is_duplicate_delivery(self, topic: str, payload: str) -> bool:
        """Whether this message is a redelivery of the one just handled.

        The broker hands us one copy per matching subscription, and "#" makes
        every documented topic match twice (see MQTT_DUPLICATE_WINDOW). The
        copies arrive in a single flush, so an identical payload repeating on
        the same topic inside the window carries no new information and is
        dropped; anything slower than the window — including the device
        genuinely republishing an unchanged value — passes through untouched.
        """
        now = time.monotonic()
        previous = self._last_delivery.get(topic)
        if (
            previous is not None
            and previous[0] == payload
            and now - previous[1] < MQTT_DUPLICATE_WINDOW
        ):
            # Do NOT refresh the timestamp: a topic republishing the same
            # payload faster than the window must not be suppressed forever.
            self._duplicate_deliveries[topic] += 1
            return True
        self._last_delivery[topic] = (payload, now)
        self._last_delivery.move_to_end(topic)
        while len(self._last_delivery) > MQTT_DUPLICATE_TRACKED_TOPICS:
            evicted, _ = self._last_delivery.popitem(last=False)
            # Keep the counter's keys a subset of the tracked topics so the
            # "#" subscription cannot grow it without bound either.
            self._duplicate_deliveries.pop(evicted, None)
        return False

    def on_mqtt_message(self, _client: Any, _userdata: Any, msg: Any) -> None:
        """Handle one received MQTT message (paho-style signature kept)."""
        topic = msg.topic
        try:
            payload = msg.payload.decode()
        except UnicodeDecodeError:
            # A raising message handler propagates into the runner task, which
            # treats it as a connection failure; a retained undecodable payload
            # would then wedge the connection in a reconnect/redeliver cycle.
            # Drop the message instead.
            _LOGGER.warning("Ignoring undecodable MQTT payload on topic %s", topic)
            return

        if self._is_duplicate_delivery(topic, payload):
            _LOGGER.debug("Dropping duplicate delivery on topic %s", topic)
            return

        if topic != POSE_TOPIC:
            _LOGGER.debug("Received MQTT message: topic=%s, payload=%s", topic, payload)

        # Handle map / path / history path meta info
        channel = self._meta_topic_channels.get(topic)
        if channel is not None:
            try:
                meta = json.loads(payload)
                self._dispatch(self._async_handle_meta, channel, meta)
            except json.JSONDecodeError:
                _LOGGER.error(
                    "Failed to parse %s meta JSON: %s", channel.label, payload[:200]
                )
            except Exception as e:
                _LOGGER.error("Error handling %s meta: %s", channel.label, e)
            return

        # Handle the real-time pose
        if topic == POSE_TOPIC:
            try:
                pose = json.loads(payload)
                self._pose = pose
                # Snapshot: a callback may (un)register others while the
                # batch is being dispatched. The Wi-Fi sampler rides the same
                # loop hop so heatmap sampling adds no extra wakeup.
                self._dispatch_batch(
                    [
                        self._sample_passage_reliability,
                        self._sample_safety_pose,
                        self._sample_wifi_cell,
                        self._sample_zone_presence,
                        *self.pose_callbacks,
                    ],
                    pose,
                )
            except json.JSONDecodeError:
                _LOGGER.error("Failed to parse pose JSON: %s", payload[:200])
            except Exception as e:
                _LOGGER.error("Error handling pose: %s", e)
            return

        # App-direction data-point traffic (vendor app commands, plus echoes
        # of our own). Logged and kept (bounded) for the diagnostics export so
        # undocumented write formats can be captured from real app usage.
        if APP_TOPIC_PATTERN.fullmatch(topic):
            _LOGGER.debug("Observed app-direction message %s: %s", topic, payload)
            self._app_dp_captures.append((time.time(), topic, payload))
            return

        # Handle the map info topic
        if topic == MAP_INFO_TOPIC:
            _LOGGER.debug("Received map info message, size: %d bytes", len(payload))
            self._handle_map_info(payload)
            return

        # Handle the device model topic
        if topic == MODEL_NAME_TOPIC:
            _LOGGER.debug("Received device model message: %s", payload)
            self._handle_model_name(payload)
            return

        # Parse the data_point topic using a regular expression
        match = TOPIC_PATTERN.fullmatch(topic)
        if not match:
            # Reached via the "#" discovery subscription: a topic outside the
            # documented namespace. Recorded (bounded) for the diagnostics
            # export — this is how the internal commander's channel gets found.
            _LOGGER.debug("Observed unhandled topic %s: %s", topic, payload[:500])
            self._unknown_topic_captures.append((time.time(), topic, payload[:500]))
            return

        try:
            dp_id = int(match.group(1))
            _LOGGER.debug("Parsed dp_id: %d from topic: %s", dp_id, topic)
        except ValueError:  # pragma: no cover - regex guarantees \d+ parses
            _LOGGER.warning("Invalid dp_id in topic: %s", topic)
            return

        # Call the corresponding callback functions
        callbacks = self.callbacks.get(dp_id)
        if callbacks:
            _LOGGER.debug("Calling %d callbacks for dp_id %d", len(callbacks), dp_id)
            self._dispatch_batch(list(callbacks), payload)
        else:
            # Help discover undocumented data points (e.g. lift alarms, schedule
            # switches, error codes): each unknown dp_id is logged once at INFO,
            # while the full payload is continuously logged at DEBUG. The latest
            # payload is also kept for the diagnostics export so undocumented
            # dps can be identified from real data without live log capture.
            truncated = payload[:500]
            self._unknown_dp_payloads[dp_id] = truncated
            # Record a timestamped trace of *changes* (skip repeats) so a chatty
            # heartbeat cannot evict the real transitions we want to decode.
            history = self._unknown_dp_history.get(dp_id)
            if history is None:
                history = deque(maxlen=UNKNOWN_DP_HISTORY_MAXLEN)
                self._unknown_dp_history[dp_id] = history
            if not history or history[-1][1] != truncated:
                now = time.time()
                history.append((now, truncated))
                # Debug logging on -> also persist the change to a restart-proof
                # JSONL file so undocumented dps can be traced across sessions.
                if _LOGGER.isEnabledFor(logging.DEBUG):
                    self._persist_unknown_dp(now, dp_id, truncated)
            if dp_id not in self._seen_unknown_dp_ids:
                self._seen_unknown_dp_ids.add(dp_id)
                _LOGGER.info(
                    "Received undocumented data point %d (no handler registered). "
                    "First payload: %s. Enable debug logging for the terramow "
                    "integration to record all payloads for this data point.",
                    dp_id,
                    payload[:500],
                )
            elif _LOGGER.isEnabledFor(logging.DEBUG):
                # Guarded: the slice would otherwise run per message even
                # with debug logging off.
                _LOGGER.debug(
                    "Unhandled data point %d payload: %s", dp_id, payload[:2000]
                )

    def register_callback(
        self, dp_id: int, callback: Callable[..., Any]
    ) -> Callable[[], None]:
        """Register a callback function for a specific dp_id.

        Returns an idempotent unsubscribe callable removing the callback.
        """
        if not callable(callback):
            raise ValueError("Callback must be a callable function.")
        if dp_id not in self.callbacks:
            self.callbacks[dp_id] = []
        self.callbacks[dp_id].append(callback)
        _LOGGER.debug(f"Callback registered for dp_id: {dp_id}")
        return _make_unsubscriber(self.callbacks[dp_id], callback)

    def register_map_callback(self, callback: Callable[..., Any]) -> Callable[[], None]:
        """Register a callback function for map info updates.

        Returns an idempotent unsubscribe callable removing the callback.
        """
        if not callable(callback):
            raise ValueError("Callback must be a callable function.")
        self.map_callbacks.append(callback)
        _LOGGER.debug("Map callback registered")
        # If map data already exists, trigger the callback immediately
        if self._map_info:
            self._dispatch(callback, self._map_info)
        return _make_unsubscriber(self.map_callbacks, callback)

    def register_pose_callback(
        self, callback: Callable[..., Any]
    ) -> Callable[[], None]:
        """Register a callback function for pose updates.

        Returns an idempotent unsubscribe callable removing the callback.
        """
        if not callable(callback):
            raise ValueError("Callback must be a callable function.")
        self.pose_callbacks.append(callback)
        _LOGGER.debug("Pose callback registered")
        if self._pose:
            self._dispatch(callback, self._pose)
        return _make_unsubscriber(self.pose_callbacks, callback)

    def register_path_callback(
        self, callback: Callable[..., Any]
    ) -> Callable[[], None]:
        """Register a callback function for path data updates.

        Returns an idempotent unsubscribe callable removing the callback.
        """
        if not callable(callback):
            raise ValueError("Callback must be a callable function.")
        self.path_callbacks.append(callback)
        _LOGGER.debug("Path callback registered")
        if self._path_data:
            self._dispatch(callback, self._path_data)
        return _make_unsubscriber(self.path_callbacks, callback)

    def register_history_path_callback(
        self, callback: Callable[..., Any]
    ) -> Callable[[], None]:
        """Register a callback function for history path data updates.

        Returns an idempotent unsubscribe callable removing the callback.
        """
        if not callable(callback):
            raise ValueError("Callback must be a callable function.")
        self.history_path_callbacks.append(callback)
        _LOGGER.debug("History path callback registered")
        if self._history_path_data:
            self._dispatch(callback, self._history_path_data)
        return _make_unsubscriber(self.history_path_callbacks, callback)

    def register_coverage_callback(
        self, callback: Callable[..., Any]
    ) -> Callable[[], None]:
        """Register a no-argument callback for archive/coverage changes.

        The session archive and the cycle coverage are also cleared by
        frames that carry no path data — the dp_113 counters restarting for
        a new job, a manual job end, a mission-state change. Views that only
        listened to map/path pushes kept drawing the previous job until the
        next path fetch, or until a reload when none followed (issue #214).

        Returns an idempotent unsubscribe callable removing the callback.
        """
        if not callable(callback):
            raise ValueError("Callback must be a callable function.")
        self.coverage_callbacks.append(callback)
        return _make_unsubscriber(self.coverage_callbacks, callback)

    def _update_map_info(self, map_info: dict[str, Any]) -> None:
        """Update map info and notify callbacks."""
        self._map_info = map_info
        _LOGGER.debug(
            "Map info updated: id=%s, name=%s, state=%s",
            map_info.get("id"),
            map_info.get("name"),
            map_info.get("map_state"),
        )
        for callback in list(self.map_callbacks):
            self._dispatch(callback, map_info)

    def _get_map_field(self, data: dict[str, Any], *keys: str) -> Any | None:
        """Get a value from among the possible field names."""
        for key in keys:
            if key in data:
                return data.get(key)
        return None

    def _build_map_info_from_map_data(
        self, map_data: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Build/complete map_info from the HTTP map data."""
        if not isinstance(map_data, dict):
            return None
        base = dict(self._map_info) if self._map_info else {}
        current_id = base.get("id")
        new_id = self._get_map_field(map_data, "id", "map_id", "mapId")
        if new_id is not None and new_id != current_id:
            base = {}
        mapped = {
            "id": new_id,
            "name": self._get_map_field(map_data, "name", "map_name", "mapName"),
            "map_state": self._get_map_field(
                map_data, "map_state", "mapState", "state"
            ),
            "regions": map_data.get("regions"),
            "clean_info": self._get_map_field(map_data, "clean_info", "cleanInfo"),
            "total_area": self._get_map_field(map_data, "total_area", "totalArea"),
            "sub_regions": self._get_map_field(map_data, "sub_regions", "subRegions"),
        }
        for key, value in mapped.items():
            if value is not None:
                base[key] = value
        if not base:
            return None
        if "map_state" not in base:
            base["map_state"] = "unknown"
        return base

    def _get_meta_seq(self, meta: dict[str, Any], label: str, warn: bool = True) -> int:
        """Parse the seq from the meta."""
        try:
            return int(meta.get("seq", -1))
        except (ValueError, TypeError):
            if warn:
                _LOGGER.warning("Invalid %s meta seq: %s", label, meta.get("seq"))
            return -1

    def _should_replace_pending(
        self, pending_meta: dict[str, Any] | None, seq: int, label: str
    ) -> bool:
        """Whether to replace the cached pending meta with the new meta."""
        if pending_meta is None:
            return True
        pending_seq = self._get_meta_seq(pending_meta, label, warn=False)
        if seq == -1:
            return pending_seq == -1
        if pending_seq == -1:
            return True
        return seq > pending_seq

    def _get_retry_delay(self, count: int) -> float:
        """Get the retry delay (in seconds)."""
        delays = [2.0, 5.0, 10.0, 30.0]
        if count < len(delays):
            return delays[count]
        return delays[-1]

    def _reset_meta_retry(self, channel: _MetaFetchChannel) -> None:
        """Clear a channel's fetch retry state."""
        channel.retry_meta = None
        channel.retry_count = 0
        if channel.retry_task and not channel.retry_task.done():
            channel.retry_task.cancel()
        channel.retry_task = None

    def _reset_pending_meta(self) -> None:
        """Clear the pending meta."""
        for channel in self._meta_channels:
            channel.pending_meta = None

    def _schedule_meta_retry(
        self, channel: _MetaFetchChannel, meta: dict[str, Any]
    ) -> None:
        """Schedule a fetch retry for a channel."""
        # Don't schedule a new retry once shutdown has started; an in-flight
        # retry that already woke and cleared its task handle could otherwise
        # spawn a fresh retry task against a torn-down entry (leaks work).
        if self._stop_event.is_set():
            return
        channel.retry_meta = meta
        if channel.retry_task and not channel.retry_task.done():
            return
        delay = self._get_retry_delay(channel.retry_count)
        channel.retry_count += 1
        channel.retry_task = self.hass.async_create_task(
            self._async_retry_meta(channel, delay)
        )

    async def _async_retry_meta(self, channel: _MetaFetchChannel, delay: float) -> None:
        """Retry a channel's fetch after a delay."""
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        channel.retry_task = None
        meta = channel.retry_meta
        if meta:
            await self._async_handle_meta(channel, meta)

    def _handle_map_info(self, payload: str) -> None:
        """Handle map info message."""
        try:
            map_info = json.loads(payload)
            self._update_map_info(map_info)

        except json.JSONDecodeError:
            _LOGGER.error("Failed to parse map info JSON: %s", payload[:200])
        except Exception as e:
            _LOGGER.error("Error handling map info: %s", e)

    def _apply_map_data(self, data: dict[str, Any]) -> None:
        """Apply fetched map data: cache it and derive/notify map info."""
        incoming_id = data.get("id")
        if (
            self._safety_map_id is not None
            and incoming_id is not None
            and incoming_id != self._safety_map_id
        ):
            self._clear_safety_state()
            self._schedule_safety_save()
        if incoming_id is not None:
            self._safety_map_id = incoming_id
        if self._restored_map_id is not None and incoming_id is not None:
            if incoming_id != self._restored_map_id:
                # The persisted segments (parked or already adopted) belong to
                # a different map than the device now serves (#239/#202).
                self._restored_session_paths = None
                self._session_path_segments = []
                self._coverage_segments = []
                self._coverage_cycle_done = False
                # Zone ids are per map: keeping the stamps would date zones
                # that no longer exist.
                self._zone_last_seen = {}
                self._schedule_session_path_save()
            self._restored_map_id = None
        old_map_id = self._map_data.get("id")
        if (
            (self._session_path_segments or self._coverage_segments)
            and old_map_id is not None
            and data.get("id") != old_map_id
        ):
            # The archived tracks belong to the previous map; drawn onto a
            # different map they would cross unrelated geometry (#214/#202).
            self._session_path_segments = []
            self._coverage_segments = []
            self._coverage_cycle_done = False
            self._schedule_session_path_save()
        # Zone "last mowed" stamps are keyed by the map's own zone ids, so on
        # a different map they would date zones that no longer exist. Checked
        # independently of the tracks above: the stamps outlive them, so a
        # map change with no archived segments must still clear them.
        if (
            self._zone_last_seen
            and old_map_id is not None
            and incoming_id is not None
            and incoming_id != old_map_id
        ):
            self._zone_last_seen = {}
            self._schedule_session_path_save()
        # Wi-Fi heatmap cells are map-frame coordinates: on a different map
        # they would paint signal readings over unrelated geometry (#200).
        if (
            self._wifi_cells
            and self._wifi_map_id is not None
            and incoming_id is not None
            and incoming_id != self._wifi_map_id
        ):
            self._wifi_cells = {}
            self._wifi_map_rev += 1
            self._schedule_wifi_map_save()
        # Fault hotspots are map-frame coordinates too: on a different map
        # they would mark spots that do not exist there (#200's policy).
        if (
            self._fault_hotspots
            and self._fault_map_id is not None
            and incoming_id is not None
            and incoming_id != self._fault_map_id
        ):
            self._fault_hotspots = []
            self._schedule_fault_save()
        # Season counts are map-frame too: on a different map they would
        # colour patches that do not exist there (#200's policy).
        if (
            self._mow_counts
            and self._mow_count_map_id is not None
            and incoming_id is not None
            and incoming_id != self._mow_count_map_id
        ):
            self._mow_counts = {}
            self._schedule_mow_count_save()
        if incoming_id is not None:
            self._wifi_map_id = incoming_id
            self._fault_map_id = incoming_id
            self._mow_count_map_id = incoming_id
        self._evaluate_map_integrity(data)
        self._map_data = data
        self._passage_reliability.set_map(data)
        if self._mission_preflight.source == "restored":
            for record in self._mission_preflight.records:
                ids = record.get("region_ids")
                if (
                    record.get("map_id") == incoming_id
                    and isinstance(ids, list)
                    and zone_geometry_signature(data, ids) == record.get("geometry")
                ):
                    self._mission_preflight.revalidate()
                    break
        map_info = self._build_map_info_from_map_data(data)
        if map_info is not None:
            self._update_map_info(map_info)

    def _clear_safety_state(self) -> None:
        """Clear map-frame breach data at a verified map boundary."""
        self._safety_previous = None
        self._safety_pending = {}
        self._safety_active = {}
        self._safety_history = []
        self._safety_indeterminate = False

    @staticmethod
    def _safety_key(detection: dict[str, Any]) -> str:
        """Stable key for deduplicating one geometry incident."""
        return f"{detection['kind']}:{detection['geometry_id']}"

    def _sample_safety_pose(self, pose: dict[str, Any]) -> None:
        """Compare one raw live pose with the current mower-served map."""
        point = pose_point(pose)
        if point is None or not self._map_data:
            return
        now_monotonic = time.monotonic()
        previous = self._safety_previous
        elapsed = None if previous is None else now_monotonic - previous[1]
        segment_ok = segment_is_observable(
            None if previous is None else previous[0], point, elapsed
        )
        self._safety_indeterminate = previous is not None and not segment_ok
        detections = evaluate_pose(
            self._map_data,
            None if previous is None else previous[0],
            point,
            allow_segment=segment_ok,
        )
        self._safety_previous = (point, now_monotonic)

        detected = {self._safety_key(item): item for item in detections}
        for key in list(self._safety_pending):
            if key not in detected:
                self._safety_pending.pop(key, None)
        for key in list(self._safety_active):
            if (
                key not in detected
                or detected.get(key, {}).get("kind") == "virtual_wall"
            ):
                self._safety_active.pop(key, None)

        for key, detection in detected.items():
            immediate = detection["kind"] == "virtual_wall"
            count = self._safety_pending.get(key, 0) + 1
            self._safety_pending[key] = count
            if key in self._safety_active or (not immediate and count < 2):
                continue
            raw_mission = (
                self.mission.value
                if isinstance(self.mission, Mission)
                else self.mission
            )
            raw_sub_mission = (
                self.sub_mission.value
                if isinstance(self.sub_mission, SubMission)
                else self.sub_mission
            )
            record = {
                **detection,
                "map_id": self._map_data.get("id"),
                "x": point[0],
                "y": point[1],
                "observed_at": dt_util.utcnow().isoformat(),
                "mission": raw_mission,
                "sub_mission": raw_sub_mission,
                "source": "live",
            }
            self._safety_active[key] = record
            self._safety_history.append(record)
            self._safety_history = self._safety_history[-SAFETY_HISTORY_MAXLEN:]
            self.hass.bus.fire(f"{DOMAIN}_safety_breach", dict(record))
            self._schedule_safety_save()

    def _get_safety_store(self) -> Store[dict[str, Any]]:
        """Lazily create the bounded safety-history store."""
        if self._safety_store is None:
            self._safety_store = Store(
                self.hass,
                SAFETY_STORE_VERSION,
                f"terramow.safety_breaches_{self.host}",
            )
        return self._safety_store

    def _safety_save_data(self) -> dict[str, Any]:
        """Return historical incidents only; live state is never restored."""
        return {
            "map_id": self._safety_map_id,
            "history": self._safety_history[-SAFETY_HISTORY_MAXLEN:],
        }

    def _schedule_safety_save(self) -> None:
        """Persist safety history soon (debounced)."""
        self._get_safety_store().async_delay_save(
            self._safety_save_data, SAFETY_SAVE_DELAY
        )

    async def async_restore_safety_history(self) -> None:
        """Restore incidents as historical until a live matching map arrives."""
        try:
            data = await self._get_safety_store().async_load()
        except Exception as err:
            _LOGGER.warning("Could not load persisted safety history: %s", err)
            return
        if not isinstance(data, dict) or not isinstance(data.get("history"), list):
            return
        self._safety_map_id = data.get("map_id")
        self._safety_history = [
            {**item, "source": "restored"}
            for item in data["history"][-SAFETY_HISTORY_MAXLEN:]
            if isinstance(item, dict)
        ]

    def _map_report_is_complete(self, data: dict[str, Any]) -> bool:
        """Whether the available device state says this map body is complete."""
        state = data.get("map_state")
        if state is None:
            state = self._map_status.get("map_state")
        if state is None:
            # Some HA-v3 map bodies omit map_state.  An id plus the documented
            # region collection is the complete HTTP body shape we can verify;
            # no undocumented field or inferred device state is used.
            return data.get("id") is not None and isinstance(data.get("regions"), list)
        return isinstance(state, str) and state == "MAP_STATE_COMPLETE"

    def _map_change_is_expected(self) -> str | None:
        """Return the reported device operation that explains a map change."""
        if isinstance(self.mission, Mission) and self.mission in MAP_MUTATION_MISSIONS:
            return str(self.mission.value)
        if bool(self._map_status.get("is_backing_up_map")):
            return "is_backing_up_map"
        if isinstance(self.sub_mission, SubMission) and self.sub_mission in (
            SubMission.SUB_MISSION_RELOCATION,
            SubMission.SUB_MISSION_SAVING_MAP,
        ):
            return str(self.sub_mission.value)
        return None

    def _set_map_integrity_baseline(
        self, snapshot: dict[str, Any], status: str, reason: str
    ) -> None:
        """Adopt a verified live snapshot and persist it."""
        self._map_integrity_baseline = snapshot
        self._map_integrity_restored = False
        self._map_integrity_state = {
            "status": status,
            "reason": reason,
            "map_id": snapshot.get("map_id"),
            "digest": geometry_digest(snapshot),
            "observed_at": dt_util.utcnow().isoformat(),
        }
        self._schedule_map_integrity_save()

    def _evaluate_map_integrity(self, data: dict[str, Any]) -> None:
        """Compare a live complete map with the last verified baseline.

        Every compared coordinate comes from two mower-served map bodies.
        Expected mapping/backup/restore operations replace the baseline
        without alerting.  A restored baseline is similarly revalidated once:
        a mismatch can have happened while HA was offline, so it is recorded
        as a replacement rather than emitted as a live change.
        """
        if not self._map_report_is_complete(data):
            self._map_integrity_state = {
                "status": "expected_change",
                "reason": "map_not_complete",
                "map_id": data.get("id"),
                "observed_at": dt_util.utcnow().isoformat(),
            }
            return

        snapshot = snapshot_map_geometry(data)
        baseline = self._map_integrity_baseline
        if baseline is None:
            self._set_map_integrity_baseline(
                snapshot, "baseline_created", "first_complete_map"
            )
            return

        if baseline.get("map_id") != snapshot.get("map_id"):
            self._set_map_integrity_baseline(
                snapshot, "expected_change", "map_switched"
            )
            return

        changed = changed_geometry_layers(baseline, snapshot)
        if self._map_integrity_restored:
            self._set_map_integrity_baseline(
                snapshot,
                "baseline_revalidated" if not changed else "baseline_replaced",
                "restored_baseline",
            )
            if changed:
                self._map_integrity_state["changed_layers"] = changed
            return

        if not changed:
            self._map_integrity_state = {
                "status": "unchanged",
                "reason": "live_comparison",
                "map_id": snapshot.get("map_id"),
                "digest": geometry_digest(baseline),
                "observed_at": dt_util.utcnow().isoformat(),
            }
            return

        reason = self._map_change_is_expected()
        previous_digest = geometry_digest(baseline)
        self._set_map_integrity_baseline(
            snapshot,
            "expected_change" if reason is not None else "unexpected_change",
            reason or "unexplained_live_change",
        )
        self._map_integrity_state["changed_layers"] = changed
        self._map_integrity_state["previous_digest"] = previous_digest
        if reason is None:
            self.hass.bus.fire(
                f"{DOMAIN}_map_integrity",
                dict(self._map_integrity_state),
            )

    def _get_map_integrity_store(self) -> Store[dict[str, Any]]:
        """Lazily create the map-integrity baseline store."""
        if self._map_integrity_store is None:
            self._map_integrity_store = Store(
                self.hass,
                MAP_INTEGRITY_STORE_VERSION,
                f"terramow.map_integrity_{self.host}",
            )
        return self._map_integrity_store

    def _map_integrity_save_data(self) -> dict[str, Any]:
        """Snapshot the verified baseline for a debounced disk write."""
        return {"baseline": self._map_integrity_baseline}

    def _schedule_map_integrity_save(self) -> None:
        """Persist the baseline now (loop-only callers).

        Baselines change rarely (new map, expected map operation), so there is
        nothing to debounce — and a delayed save would park a bound method (a
        strong hub reference) on the global timer/final-write listeners, which
        keeps the hub alive across a config-entry reload.
        """
        self.hass.async_create_task(
            self._get_map_integrity_store().async_save(self._map_integrity_save_data())
        )

    async def async_restore_map_integrity(self) -> None:
        """Restore a baseline, parked until a matching live map revalidates it."""
        try:
            data = await self._get_map_integrity_store().async_load()
        except Exception as err:
            _LOGGER.warning("Could not load persisted map-integrity baseline: %s", err)
            return
        baseline = (data or {}).get("baseline")
        if not isinstance(baseline, dict):
            return
        self._map_integrity_baseline = baseline
        self._map_integrity_restored = True
        self._map_integrity_state = {
            "status": "restored_unverified",
            "map_id": baseline.get("map_id"),
            "digest": geometry_digest(baseline),
        }

    def _maybe_archive_session_path(self, new_data: dict[str, Any]) -> None:
        """Preserve the outgoing mow track when the path resets mid-session.

        The firmware clears the realtime path whenever the mower docks — also
        for a mid-session recharge — which made everything mowed before the
        dock vanish from the map (issue #214). When the incoming payload does
        not carry the cached points any more while the ``active_mission`` latch
        still reports a running session, the lost mowing points are archived as
        finished segments; the scene keeps drawing them until the session
        completes or a new one starts.

        Only points the payload actually *lost* are archived — see
        ``_lost_path_points``. The firmware rewrites the current path in place
        (sliding its bounded window, moving the provisional tail point,
        decimating a long track), and re-archiving the whole cached track on
        every such push flooded the archives with duplicates of the current
        leg until the budget evicted the earlier ones (issues #326/#332).
        """
        old_data = self._path_data
        old_points = old_data.get("points")
        if not isinstance(old_points, list) or not old_points:
            return
        if new_data.get("map_id") != old_data.get("map_id"):
            # A map switch, not a mid-session reset: the old track belongs to
            # the previous map and is dropped with it.
            return
        if old_data is self._finished_session_path:
            # The cached track is the final leg of a job that already ended:
            # it must not be archived into the session replacing it (issue
            # #326). While the payload still carries the same path id it is
            # still that finished leg — keep the exemption on it.
            if old_data.get("id") == new_data.get("id"):
                self._finished_session_path = new_data
            return
        lost_points = _lost_path_points(old_data, new_data)
        if lost_points is None:
            return  # the same path: unchanged, grown or rewritten in place
        if self.active_mission == Mission.MISSION_IDLE:
            return  # no running session: the normal end-of-job clear
        # Archive each contiguous mowing run on its own: a leg that transited
        # between areas is not one straight segment, so a single archived
        # segment would draw a phantom diagonal across the transit gap.
        archived = 0
        for run in extract_cleaning_path_runs({"points": lost_points}):
            if len(run) < 2:
                continue
            simplified = simplify_path_pixels(
                [(point["x"], point["y"]) for point in run],
                SESSION_PATH_SIMPLIFY_EPSILON_MM,
                SESSION_PATH_SIMPLIFY_MIN_SEGMENT_MM,
            )
            if len(simplified) < 2:
                continue
            segment = [{"x": x, "y": y} for x, y in simplified]
            if segment in self._session_path_segments:
                # The firmware re-served an already-archived track; a second
                # copy only burns budget (issue #326).
                continue
            self._session_path_segments.append(segment)
            # Coverage stores its own coarser copy (wide swath needs less
            # detail) — a separate object, not the shared session segment.
            cov = _slim_coverage_segment(run)
            if cov is not None:
                self._coverage_segments.append(cov)
            archived += 1
        if not archived:
            return
        self._compact_archives()
        self._schedule_session_path_save()
        _LOGGER.debug(
            "Archived %d session path segment(s) (%d total)",
            archived,
            len(self._session_path_segments),
        )

    def _harvest_current_path_into_coverage(self) -> None:
        """Fold the live path's mow track into the cycle coverage (#202).

        Called when a session ends: the realtime path still holds the final
        leg (the mid-session legs were archived on their resets), and the
        device is about to clear it.
        """
        harvested = 0
        for run in extract_cleaning_path_runs(self._path_data):
            if len(run) < 2:
                continue
            cov = _slim_coverage_segment(run)
            if cov is None:
                continue
            self._coverage_segments.append(cov)
            harvested += 1
        if harvested:
            self._compact_archives()

    def _compact_archives(self) -> None:
        """Keep both archives inside their point budgets (issue #326)."""
        _compact_segments(
            self._session_path_segments,
            MAX_SESSION_PATH_POINTS,
            MIN_SESSION_PATH_SEGMENT_POINTS,
            SESSION_PATH_SIMPLIFY_EPSILON_MM,
            SESSION_PATH_MAX_SIMPLIFY_MM,
        )
        _compact_segments(
            self._coverage_segments,
            MAX_COVERAGE_POINTS,
            MIN_COVERAGE_SEGMENT_POINTS,
            COVERAGE_SIMPLIFY_EPSILON_MM,
            COVERAGE_MAX_SIMPLIFY_MM,
        )

    @property
    def coverage_segments(self) -> list[list[dict[str, Any]]]:
        """Cycle-level mowed coverage segments (issue #202)."""
        return self._coverage_segments

    @property
    def path_archive_health(self) -> dict[str, Any]:
        """How healthy the two map archives are, for diagnostics."""
        return {
            "session_path": _archive_health(
                self._session_path_segments,
                MAX_SESSION_PATH_POINTS,
                MIN_SESSION_PATH_SEGMENT_POINTS,
            ),
            "coverage": _archive_health(
                self._coverage_segments,
                MAX_COVERAGE_POINTS,
                MIN_COVERAGE_SEGMENT_POINTS,
            ),
        }

    @property
    def wifi_map_cells(self) -> dict[tuple[int, int], float]:
        """Self-sampled Wi-Fi heatmap cells: grid cell -> EMA signal %."""
        return self._wifi_cells

    @property
    def wifi_map_rev(self) -> int:
        """Revision counter, bumped whenever a heatmap cell visibly changes."""
        return self._wifi_map_rev

    def _sample_wifi_cell(self, pose: dict[str, Any]) -> None:
        """Fold the latest dp_109 signal % into the pose's heatmap cell.

        Runs on the event loop (dispatched with the pose callbacks). An EMA
        per cell lets fresh mows overwrite stale signal reality; the revision
        only bumps when the rounded value changes, so the scene payload and
        the debounced save aren't churned by noise.
        """
        signal = self._wifi_signal
        if signal is None or not isinstance(pose, dict):
            return
        x = pose.get("x")
        y = pose.get("y")
        if (
            not isinstance(x, (int, float))
            or not isinstance(y, (int, float))
            or isinstance(x, bool)
            or isinstance(y, bool)
        ):
            return
        if self._wifi_map_id is None:
            self._wifi_map_id = self._map_data.get("id")
        cell = (round(x / WIFI_CELL_MM), round(y / WIFI_CELL_MM))
        prev = self._wifi_cells.get(cell)
        value = (
            float(signal) if prev is None else prev + WIFI_EMA_ALPHA * (signal - prev)
        )
        self._wifi_cells[cell] = value
        if prev is not None and round(value) == round(prev):
            return  # no visible change — skip the rev bump and save
        if len(self._wifi_cells) > MAX_WIFI_CELLS:
            # Bound the grid: drop the oldest-inserted cells (dict order).
            for key in list(self._wifi_cells)[: len(self._wifi_cells) - MAX_WIFI_CELLS]:
                del self._wifi_cells[key]
        self._wifi_map_rev += 1
        self._schedule_wifi_map_save()

    # --- fault hotspots ---------------------------------------------------
    #
    # A stuck mower is reported as an error code and nothing else: the app
    # tells you it happened, never where. But the pose stream says where the
    # mower was standing at that moment, and pairing the two turns a season of
    # faults into a map of the spots that actually cause them — the tree root,
    # the soft patch by the pond, the gap it always wedges itself into.

    def _passage_observation_count(self) -> int:
        return sum(
            len(items)
            for stats in self._passage_reliability.stats.values()
            for items in stats.values()
            if isinstance(items, list)
        )

    def _sample_passage_reliability(self, pose: dict[str, Any]) -> None:
        """Measure passage outcomes from unambiguous live pose evidence."""
        x = pose.get("x")
        y = pose.get("y")
        if (
            not isinstance(x, (int, float))
            or isinstance(x, bool)
            or not isinstance(y, (int, float))
            or isinstance(y, bool)
        ):
            return
        before = self._passage_observation_count()
        self._passage_reliability.observe_pose(
            point=(float(x), float(y)),
            now=dt_util.utcnow().timestamp(),
            zone_id=self._zone_at(float(x), float(y)),
        )
        if self._passage_observation_count() != before:
            self._schedule_passage_save()

    def _record_passage_fault(self) -> None:
        """Associate a new fault only with one uniquely nearby passage."""
        x = self._pose.get("x")
        y = self._pose.get("y")
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            return
        before = self._passage_observation_count()
        self._passage_reliability.observe_fault(
            (float(x), float(y)), dt_util.utcnow().timestamp()
        )
        if self._passage_observation_count() != before:
            self._schedule_passage_save()

    def _get_passage_store(self) -> Store[dict[str, Any]]:
        if self._passage_store is None:
            self._passage_store = Store(
                self.hass,
                PASSAGE_STORE_VERSION,
                f"terramow.passage_reliability_{self.host}",
            )
        return self._passage_store

    def _schedule_passage_save(self) -> None:
        self._get_passage_store().async_delay_save(
            self._passage_reliability.dump, PASSAGE_SAVE_DELAY
        )

    async def async_restore_passage_reliability(self) -> None:
        """Restore historical passage evidence pending exact geometry match."""
        try:
            data = await self._get_passage_store().async_load()
        except Exception as err:
            _LOGGER.warning("Could not load passage reliability: %s", err)
            return
        self._passage_reliability.restore(data)

    @property
    def passage_reliability(self) -> list[dict[str, Any]]:
        """Deterministic graph edges with bounded observed evidence."""
        return self._passage_reliability.diagnostics(dt_util.utcnow().timestamp())

    def _record_fault_hotspots(self, errors: list[Any]) -> None:
        """Stamp the current pose for every error code that is newly present.

        Derived state (see the AGENTS.md contract): both halves are device
        reports — the dp_116 error list and the pose it was standing at.
        Only *newly appeared* codes are recorded, so a fault that persists for
        minutes leaves one marker rather than one per push.

        Reset boundaries: bounded to MAX_FAULT_HOTSPOTS (oldest dropped), and
        cleared when the device serves a different map, since the coordinates
        are map-frame.
        """
        previous = {
            entry.get("code") for entry in self._error_list if isinstance(entry, dict)
        }
        x = self._pose.get("x")
        y = self._pose.get("y")
        if (
            not isinstance(x, (int, float))
            or not isinstance(y, (int, float))
            or isinstance(x, bool)
            or isinstance(y, bool)
        ):
            return  # no pose yet: a fault with no location is not a hotspot
        touched = False
        for entry in errors:
            if not isinstance(entry, dict):
                continue
            code = entry.get("code")
            if code in previous:
                continue
            touched = True
            self._merge_fault_hotspot(float(x), float(y), code)
        if touched:
            self._fault_map_id = self._map_data.get("id")
            del self._fault_hotspots[:-MAX_FAULT_HOTSPOTS]
            self._schedule_fault_save()

    def _merge_fault_hotspot(self, x: float, y: float, code: Any) -> None:
        """Fold a fault into a nearby hotspot of the same code, or add one.

        Merging is the point: three stalls within half a metre of the same
        root are one problem spot, and drawing them as three markers would
        hide exactly the repetition worth seeing.
        """
        for hotspot in self._fault_hotspots:
            if hotspot["code"] != code:
                continue
            if (
                math.dist((hotspot["x"], hotspot["y"]), (x, y))
                <= FAULT_HOTSPOT_MERGE_MM
            ):
                hotspot["count"] += 1
                hotspot["last_seen"] = dt_util.utcnow().isoformat()
                # Move to the running mean so the marker settles on the spot.
                weight = hotspot["count"]
                hotspot["x"] += (x - hotspot["x"]) / weight
                hotspot["y"] += (y - hotspot["y"]) / weight
                return
        self._fault_hotspots.append(
            {
                "x": x,
                "y": y,
                "code": code,
                "count": 1,
                "last_seen": dt_util.utcnow().isoformat(),
            }
        )

    @property
    def fault_hotspots(self) -> list[dict[str, Any]]:
        """Recorded fault locations in map-frame millimetres."""
        return self._fault_hotspots

    def _get_fault_store(self) -> Store[dict[str, Any]]:
        """Lazily create the disk store for the fault hotspots."""
        if self._fault_store is None:
            self._fault_store = Store(
                self.hass, FAULT_STORE_VERSION, f"terramow.faults_{self.host}"
            )
        return self._fault_store

    def _fault_save_data(self) -> dict[str, Any]:
        """Snapshot the hotspots for the debounced disk write."""
        return {"map_id": self._fault_map_id, "hotspots": self._fault_hotspots}

    def _schedule_fault_save(self) -> None:
        """Persist the hotspots soon (debounced; loop-only callers)."""
        self._get_fault_store().async_delay_save(
            self._fault_save_data, FAULT_SAVE_DELAY
        )

    async def async_restore_fault_hotspots(self) -> None:
        """Load the hotspots a previous run persisted.

        The whole value is in the accumulation across a season, so these
        outlive restarts by design; a map change clears them in
        _apply_map_data (same policy as the Wi-Fi cells).
        """
        try:
            data = await self._get_fault_store().async_load()
        except Exception as err:  # corrupt store must never block setup
            _LOGGER.warning("Could not load persisted fault hotspots: %s", err)
            return
        hotspots = (data or {}).get("hotspots")
        if not isinstance(hotspots, list):
            return
        restored = [
            entry
            for entry in hotspots
            if isinstance(entry, dict)
            and isinstance(entry.get("x"), (int, float))
            and isinstance(entry.get("y"), (int, float))
        ]
        self._fault_hotspots = restored[-MAX_FAULT_HOTSPOTS:]
        self._fault_map_id = (data or {}).get("map_id")

    # --- season heatmap ---------------------------------------------------
    #
    # The coverage layer answers "did this cycle cover the lawn". Over a
    # season the more useful question is "which patches does it keep missing"
    # — a strip the mower skips every second run looks fine in any single
    # cycle and only shows up when the cycles are stacked.

    def _harvest_cycle_into_mow_counts(self) -> None:
        """Fold the finished cycle's track into the season counts.

        Each cell the cycle touched is incremented by exactly one, however
        many times the mower drove through it: the number means "cycles that
        reached here", which is what makes a pale patch mean something.

        Called when a cycle ends, from the same frame that finalises the
        coverage — after that the next session clears it.
        """
        touched: set[tuple[int, int]] = set()
        for segment in self._coverage_segments:
            for point in segment:
                x = point.get("x")
                y = point.get("y")
                if (
                    isinstance(x, (int, float))
                    and isinstance(y, (int, float))
                    and not isinstance(x, bool)
                    and not isinstance(y, bool)
                ):
                    touched.add(
                        (
                            round(x / MOW_COUNT_CELL_MM),
                            round(y / MOW_COUNT_CELL_MM),
                        )
                    )
        if not touched:
            return
        for cell in touched:
            self._mow_counts[cell] = self._mow_counts.get(cell, 0) + 1
        if len(self._mow_counts) > MAX_MOW_COUNT_CELLS:
            # Bound the grid: drop the oldest-inserted cells (dict order).
            for key in list(self._mow_counts)[
                : len(self._mow_counts) - MAX_MOW_COUNT_CELLS
            ]:
                del self._mow_counts[key]
        self._mow_count_map_id = self._map_data.get("id")
        self._schedule_mow_count_save()

    @property
    def mow_counts(self) -> dict[tuple[int, int], int]:
        """Grid cell -> number of finished cycles that covered it."""
        return self._mow_counts

    def _get_mow_count_store(self) -> Store[dict[str, Any]]:
        """Lazily create the disk store for the season heatmap."""
        if self._mow_count_store is None:
            self._mow_count_store = Store(
                self.hass,
                MOW_COUNT_STORE_VERSION,
                f"terramow.mow_counts_{self.host}",
            )
        return self._mow_count_store

    def _mow_count_save_data(self) -> dict[str, Any]:
        """Snapshot the counts for the debounced disk write."""
        return {
            "map_id": self._mow_count_map_id,
            "cells": {
                f"{gx},{gy}": count for (gx, gy), count in self._mow_counts.items()
            },
        }

    def _schedule_mow_count_save(self) -> None:
        """Persist the counts soon (debounced; loop-only callers)."""
        self._get_mow_count_store().async_delay_save(
            self._mow_count_save_data, MOW_COUNT_SAVE_DELAY
        )

    async def async_restore_mow_counts(self) -> None:
        """Load the season counts a previous run persisted.

        A season's worth of cycles is the entire point, so these outlive
        restarts by design; a map change clears them in _apply_map_data.
        """
        try:
            data = await self._get_mow_count_store().async_load()
        except Exception as err:  # corrupt store must never block setup
            _LOGGER.warning("Could not load persisted mow counts: %s", err)
            return
        cells = (data or {}).get("cells")
        if not isinstance(cells, dict):
            return
        restored: dict[tuple[int, int], int] = {}
        for key, value in cells.items():
            try:
                gx_str, gy_str = str(key).split(",")
                count = int(value)
            except (ValueError, TypeError):
                continue
            if count > 0:
                restored[(int(gx_str), int(gy_str))] = count
        self._mow_counts = restored
        self._mow_count_map_id = (data or {}).get("map_id")

    # --- per-zone last-mowed ----------------------------------------------
    #
    # A stamp per map sub-region of the last time a pose was observed inside
    # it: "the terrace hasn't been mowed in ten days" becomes an automation
    # trigger the app cannot offer.

    def _sample_zone_presence(self, pose: dict[str, Any]) -> None:
        """Stamp the zone the mower is standing in right now.

        Derived state (see the AGENTS.md contract): the value is the last time
        the device reported a pose inside a zone's boundary — an observation,
        not an inferred mowing schedule. Sampled on an interval because the
        pose arrives at ~2 Hz and the answer cannot change that fast.

        Reset boundaries: a stamp belongs to the map it was taken on and is
        dropped when the map changes (see _apply_map_data); nothing is
        stamped while the mower sits in its dock outside every zone.
        """
        if not isinstance(pose, dict):
            return
        now = time.monotonic()
        sampled_at = self._zone_sampled_at
        if sampled_at is not None and now - sampled_at < ZONE_PRESENCE_SAMPLE_SECONDS:
            return
        x = pose.get("x")
        y = pose.get("y")
        if (
            not isinstance(x, (int, float))
            or not isinstance(y, (int, float))
            or isinstance(x, bool)
            or isinstance(y, bool)
        ):
            return
        self._zone_sampled_at = now
        zone_id = self._zone_at(float(x), float(y))
        if zone_id is None:
            return
        self._zone_last_seen[zone_id] = dt_util.utcnow().isoformat()
        self._schedule_session_path_save()

    def _zone_at(self, x: float, y: float) -> int | None:
        """The id of the sub-region containing a map point, if any."""
        for region in self._map_data.get("regions") or []:
            if not isinstance(region, dict):
                continue
            for sub in region.get("sub_regions") or []:
                if not isinstance(sub, dict):
                    continue
                zone_id = sub.get("id")
                raw_boundary = sub.get("boundary") or []
                if isinstance(raw_boundary, dict):
                    raw_boundary = raw_boundary.get("points") or []
                boundary = [
                    (point.get("x"), point.get("y"))
                    for point in raw_boundary
                    if isinstance(point, dict)
                ]
                if not isinstance(zone_id, int) or len(boundary) < 3:
                    continue
                if any(px is None or py is None for px, py in boundary):
                    continue
                if point_in_polygon((x, y), boundary):  # type: ignore[arg-type]
                    return zone_id
        return None

    @property
    def zone_last_seen(self) -> dict[int, str]:
        """Zone id -> ISO timestamp of the last pose seen inside that zone."""
        return self._zone_last_seen

    def _get_zone_policy_store(self) -> Store[dict[str, Any]]:
        """Lazily create the per-zone policy store."""
        if self._zone_policy_store is None:
            self._zone_policy_store = Store(
                self.hass,
                ZONE_POLICY_STORE_VERSION,
                f"terramow.zone_policies_{self.host}",
            )
        return self._zone_policy_store

    def _zone_names(self) -> dict[int, str | None]:
        """Current device-reported zone names keyed by stable region id."""
        names: dict[int, str | None] = {}
        for region in self._map_data.get("regions") or []:
            if not isinstance(region, dict):
                continue
            for zone in region.get("sub_regions") or []:
                if not isinstance(zone, dict):
                    continue
                zone_id = zone.get("id")
                if isinstance(zone_id, int) and not isinstance(zone_id, bool):
                    name = zone.get("name")
                    names[zone_id] = name if isinstance(name, str) and name else None
        return names

    @property
    def current_zone_ids(self) -> set[int]:
        """IDs of the zones (sub-regions) on the current device-reported map."""
        return set(self._zone_names())

    async def async_set_zone_policies(self, policies: dict[Any, Any]) -> None:
        """Validate and persist policies bound to the current map and zone name."""
        normalized: dict[int, dict[str, Any]] = {}
        names = self._zone_names()
        for raw_id, raw_policy in policies.items():
            try:
                zone_id = int(raw_id)
            except (TypeError, ValueError) as err:
                raise HomeAssistantError(f"Invalid zone id: {raw_id}") from err
            if isinstance(raw_id, bool) or not isinstance(raw_policy, dict):
                raise HomeAssistantError(f"Invalid policy for zone {raw_id}")
            normalized[zone_id] = {
                **raw_policy,
                "map_id": self._map_data.get("id"),
                "expected_name": names.get(zone_id),
            }
        self._zone_policies = normalized
        await self._get_zone_policy_store().async_save(
            {"policies": {str(key): value for key, value in normalized.items()}}
        )

    async def async_restore_zone_policies(self) -> None:
        """Restore policies; the planner revalidates map id/name on every run."""
        try:
            data = await self._get_zone_policy_store().async_load()
        except Exception as err:
            _LOGGER.warning("Could not load zone policies: %s", err)
            return
        policies = (data or {}).get("policies")
        if not isinstance(policies, dict):
            return
        restored: dict[int, dict[str, Any]] = {}
        for raw_id, policy in policies.items():
            try:
                zone_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if isinstance(policy, dict):
                restored[zone_id] = policy
        self._zone_policies = restored

    async def async_plan_due_zones(
        self,
        *,
        policies: dict[Any, Any] | None = None,
        unknown_choice: str = "ask",
    ) -> dict[str, Any]:
        """Return a fresh, fully explained plan and optionally store policies."""
        if policies is not None:
            await self.async_set_zone_policies(policies)
        self._last_zone_plan = build_zone_plan(
            map_data=self._map_data,
            last_seen=self._zone_last_seen,
            policies=self._zone_policies,
            unknown_choice=unknown_choice,
            now=dt_util.utcnow(),
        )
        return dict(self._last_zone_plan)

    async def async_start_due_zones(
        self,
        *,
        policies: dict[Any, Any] | None = None,
        unknown_choice: str = "ask",
    ) -> dict[str, Any]:
        """Plan and explicitly start exactly its due region ids."""
        plan = await self.async_plan_due_zones(
            policies=policies, unknown_choice=unknown_choice
        )
        if plan["blocked_on_unknown"]:
            raise HomeAssistantError(
                "Zone plan has unknown last-observed state; choose include or exclude"
            )
        region_ids = plan["region_ids"]
        if region_ids:
            await self.async_start_select_region_clean(region_ids)
        return plan

    @property
    def last_zone_plan(self) -> dict[str, Any] | None:
        """Last short-lived plan for diagnostics; recompute before starting."""
        return dict(self._last_zone_plan) if self._last_zone_plan is not None else None

    # --- wear forecast ----------------------------------------------------
    #
    # The maintenance counters say how much of a service interval is used, not
    # when it will be up: the blade counter runs on operating time, so turning
    # it into a date needs a mowing rate. Rather than assume one, the rate is
    # measured — the oldest surviving (time, counter) sample per counter is
    # kept, and the forecast is the straight line through it and the current
    # reading. No samples, no forecast.

    def _note_counter_sample(self, key: str, payload: Any) -> None:
        """Feed a raw dp_125/dp_126 payload into the wear anchors."""
        if not isinstance(payload, dict):
            return
        value = payload.get("int_value")
        if isinstance(value, bool) or not isinstance(value, int):
            return
        self.note_wear_sample(key, value)

    def note_wear_sample(self, key: str, used_minutes: int) -> None:
        """Record a maintenance counter reading for the wear forecast.

        The anchor is replaced when the counter goes *backwards*, which is
        what a reset looks like — extrapolating across a reset would produce
        a date from a rate that never happened.
        """
        anchor = self._wear_anchors.get(key)
        if anchor is not None and used_minutes >= anchor[1]:
            return
        self._wear_anchors[key] = (dt_util.utcnow().isoformat(), used_minutes)
        self._schedule_wear_save()

    def wear_forecast(self, key: str, used_minutes: int, cycle_minutes: int) -> Any:
        """When the counter is projected to reach its service interval.

        Returns a timezone-aware datetime, or None while there is not enough
        observation to say anything honest: no anchor, too short a window, a
        counter that has not moved, or one already past its interval (the
        answer there is "now", which the maintenance entities already say).
        """
        anchor = self._wear_anchors.get(key)
        if anchor is None:
            return None
        try:
            anchored_at = dt_util.parse_datetime(anchor[0])
        except ValueError:
            return None
        # A naive stamp (hand-edited or foreign store) cannot be compared with
        # the aware clock; refuse it rather than guess its timezone.
        if anchored_at is None or anchored_at.tzinfo is None:
            return None
        now = dt_util.utcnow()
        elapsed = (now - anchored_at).total_seconds()
        advanced = used_minutes - anchor[1]
        if elapsed < WEAR_MIN_WINDOW_SECONDS or advanced <= 0:
            return None
        remaining = cycle_minutes - used_minutes
        if remaining <= 0:
            return None
        # Counter minutes per elapsed second, then the seconds still to go.
        seconds_left = remaining * (elapsed / advanced)
        try:
            return now + timedelta(seconds=seconds_left)
        except OverflowError:
            # A long window with almost no use can project past datetime.max;
            # clamping would present an arbitrary date as a forecast.
            return None

    def wear_window(self, key: str) -> dict[str, Any] | None:
        """The observation the forecast rests on, for the entity attributes."""
        anchor = self._wear_anchors.get(key)
        if anchor is None:
            return None
        return {"observed_since": anchor[0], "observed_from_minutes": anchor[1]}

    def _get_wear_store(self) -> Store[dict[str, Any]]:
        """Lazily create the disk store for the wear anchors."""
        if self._wear_store is None:
            self._wear_store = Store(
                self.hass, WEAR_STORE_VERSION, f"terramow.wear_{self.host}"
            )
        return self._wear_store

    def _wear_save_data(self) -> dict[str, Any]:
        """Snapshot the anchors for the debounced disk write."""
        return {
            "anchors": {
                key: [stamp, value]
                for key, (stamp, value) in self._wear_anchors.items()
            }
        }

    def _schedule_wear_save(self) -> None:
        """Persist the anchors soon (debounced; loop-only callers)."""
        self._get_wear_store().async_delay_save(self._wear_save_data, WEAR_SAVE_DELAY)

    async def async_restore_wear_anchors(self) -> None:
        """Load the anchors a previous run persisted.

        Without this the observation window would restart on every reload and
        the forecast would never mature past its minimum window.
        """
        try:
            data = await self._get_wear_store().async_load()
        except Exception as err:  # corrupt store must never block setup
            _LOGGER.warning("Could not load persisted wear anchors: %s", err)
            return
        anchors = (data or {}).get("anchors")
        if not isinstance(anchors, dict):
            return
        for key, value in anchors.items():
            if (
                isinstance(value, (list, tuple))
                and len(value) == 2
                and isinstance(value[0], str)
                and isinstance(value[1], int)
                and not isinstance(value[1], bool)
            ):
                self._wear_anchors[str(key)] = (value[0], value[1])

    def _get_wifi_map_store(self) -> Store[dict[str, Any]]:
        """Lazily create the disk store for the Wi-Fi heatmap cells."""
        if self._wifi_map_store is None:
            self._wifi_map_store = Store(
                self.hass,
                WIFI_MAP_STORE_VERSION,
                f"terramow.wifi_map_{self.host}",
            )
        return self._wifi_map_store

    def _wifi_map_save_data(self) -> dict[str, Any]:
        """Snapshot the heatmap for the debounced disk write."""
        return {
            "map_id": self._wifi_map_id,
            "cells": {
                f"{gx},{gy}": round(value, 1)
                for (gx, gy), value in self._wifi_cells.items()
            },
        }

    def _schedule_wifi_map_save(self) -> None:
        """Persist the heatmap soon (debounced; loop-only callers)."""
        self._get_wifi_map_store().async_delay_save(
            self._wifi_map_save_data, WIFI_MAP_SAVE_DELAY
        )

    async def async_restore_wifi_map(self) -> None:
        """Load the heatmap a previous run persisted.

        Restored unconditionally — the cells survive restarts by design; a
        map mismatch clears them in ``_apply_map_data`` (same policy as the
        cycle coverage).
        """
        try:
            data = await self._get_wifi_map_store().async_load()
        except Exception as err:  # corrupt store must never block setup
            _LOGGER.warning("Could not load persisted Wi-Fi heatmap: %s", err)
            return
        cells = (data or {}).get("cells")
        if not isinstance(cells, dict) or not cells:
            return
        restored: dict[tuple[int, int], float] = {}
        for key, value in cells.items():
            try:
                gx_str, gy_str = str(key).split(",")
                restored[(int(gx_str), int(gy_str))] = float(value)
            except (ValueError, TypeError):
                continue  # skip malformed entries, keep the rest
        if restored:
            self._wifi_cells = dict(list(restored.items())[-MAX_WIFI_CELLS:])
            self._wifi_map_id = (data or {}).get("map_id")
            self._wifi_map_rev += 1

    def _get_session_path_store(self) -> Store[dict[str, Any]]:
        """Lazily create the disk store for the archived session segments."""
        if self._session_path_store is None:
            self._session_path_store = Store(
                self.hass,
                SESSION_PATH_STORE_VERSION,
                f"terramow.session_paths_{self.host}",
            )
        return self._session_path_store

    def _session_path_save_data(self) -> dict[str, Any]:
        """Snapshot the archived segments for the debounced disk write."""
        return {
            "map_id": self._map_data.get("id"),
            "segments": self._session_path_segments,
            "coverage_segments": self._coverage_segments,
            "coverage_cycle_done": self._coverage_cycle_done,
            "zone_last_seen": {
                str(zone_id): stamp for zone_id, stamp in self._zone_last_seen.items()
            },
        }

    def _schedule_session_path_save(self) -> None:
        """Persist the archived segments soon (debounced; loop-only callers).

        Every change to the archived tracks and the cycle coverage is
        persisted through here, which makes it the one place that also tells
        the live views (map card, camera) to redraw.
        """
        self._get_session_path_store().async_delay_save(
            self._session_path_save_data, SESSION_PATH_SAVE_DELAY
        )
        self._dispatch_batch(list(self.coverage_callbacks))

    async def async_restore_session_paths(self) -> None:
        """Load segments a previous run persisted; park them until dp_113.

        Whether they still belong to a *running* session can only be decided
        once the device reports its work counters, so they are held in
        ``_restored_session_paths`` and adopted or discarded there (#239).
        """
        try:
            data = await self._get_session_path_store().async_load()
        except Exception as err:  # corrupt store must never block setup
            _LOGGER.warning("Could not load persisted session paths: %s", err)
            return
        coverage = (data or {}).get("coverage_segments")
        if isinstance(coverage, list) and coverage:
            # Cycle coverage is restored unconditionally: it survives session
            # boundaries by design; a map mismatch clears it in
            # _apply_map_data (issue #202).
            self._coverage_segments = list(coverage)
            _compact_segments(
                self._coverage_segments,
                MAX_COVERAGE_POINTS,
                MIN_COVERAGE_SEGMENT_POINTS,
                COVERAGE_SIMPLIFY_EPSILON_MM,
                COVERAGE_MAX_SIMPLIFY_MM,
            )
            self._coverage_cycle_done = bool((data or {}).get("coverage_cycle_done"))
            self._restored_map_id = (data or {}).get("map_id")
        stamps = (data or {}).get("zone_last_seen")
        if isinstance(stamps, dict):
            # Restored, not live: the stamps are only kept while the device
            # still serves the map they were taken on — _apply_map_data drops
            # them otherwise (AGENTS.md rule 6).
            self._zone_last_seen = {
                int(zone_id): stamp
                for zone_id, stamp in stamps.items()
                if str(zone_id).lstrip("-").isdigit() and isinstance(stamp, str)
            }
            self._restored_map_id = (data or {}).get("map_id")
        segments = (data or {}).get("segments")
        if isinstance(segments, list) and segments:
            self._restored_session_paths = segments
            self._restored_map_id = (data or {}).get("map_id")
            _LOGGER.debug(
                "Parked %d persisted session path segments pending dp_113",
                len(segments),
            )

    def _adopt_or_discard_restored_paths(self, work: dict[str, Any]) -> None:
        """First dp_113 after a restart decides the parked segments' fate.

        Non-zero session counters and no completion flag mean the job the
        segments belong to is still open — re-adopt them. A zeroed or
        completed frame means the job ended while HA was down: discard.
        """
        restored = self._restored_session_paths
        self._restored_session_paths = None
        if restored is None:
            return

        session_open = work.get(
            "is_completed"
        ) is not True and self._work_counters_positive(work)
        current_map_id = self._map_data.get("id")
        map_matches = (
            self._restored_map_id is None
            or current_map_id is None
            or current_map_id == self._restored_map_id
        )
        if session_open and map_matches:
            self._session_path_segments = restored + self._session_path_segments
            for segment in restored:
                if segment not in self._coverage_segments:
                    self._coverage_segments.append(segment)
            self._compact_archives()
            _LOGGER.info(
                "Restored %d session path segments from before the restart",
                len(restored),
            )
        else:
            self._restored_map_id = None
            _LOGGER.debug(
                "Discarded persisted session paths (session %s, map %s)",
                "open" if session_open else "over",
                "match" if map_matches else "mismatch",
            )
        self._schedule_session_path_save()

    def _apply_path_data(self, data: dict[str, Any]) -> None:
        """Apply fetched path data: cache it and notify path callbacks."""
        self._maybe_archive_session_path(data)
        self._path_data = data
        for callback in self.path_callbacks:
            self.hass.async_create_task(callback(data))

    def _apply_history_path_data(self, data: dict[str, Any]) -> None:
        """Apply fetched history path data: cache it and notify callbacks."""
        self._history_path_data = data
        for callback in self.history_path_callbacks:
            self.hass.async_create_task(callback(data))

    async def _async_handle_meta(
        self, channel: _MetaFetchChannel, meta: dict[str, Any]
    ) -> None:
        """Handle a channel's meta message and fetch its data via HTTP."""
        seq = self._get_meta_seq(meta, channel.label)

        # When a new session starts (map created/switched/restored, new mowing
        # run) the device republishes meta with a seq counted from 0 again.
        # Without this reset the new meta is dropped by the seq <= channel.seq
        # guard and the stale data stays visible (e.g. the camera keeps showing
        # the old map) until the integration is reloaded. Treat a backward seq
        # as a reset.
        if seq != -1 and channel.seq != -1 and seq < channel.seq:
            _LOGGER.info(
                "%s seq went backward (%d -> %d); treating as new session",
                channel.label.capitalize(),
                channel.seq,
                seq,
            )
            channel.seq = -1
            channel.etag = None
        if seq != -1 and seq <= channel.seq:
            return
        if seq != -1 and seq > channel.seq:
            self._reset_meta_retry(channel)
        if seq == -1:
            now = time.monotonic()
            if (now - channel.no_seq_last_fetch) < self._no_seq_min_interval:
                return
        if channel.fetching:
            if self._should_replace_pending(channel.pending_meta, seq, channel.label):
                channel.pending_meta = meta
            return

        channel.fetching = True
        try:
            data, etag, ok, _not_modified = await self._async_fetch_json(
                meta, channel.etag
            )
            if ok:
                if seq != -1:
                    channel.seq = seq
                else:
                    channel.no_seq_last_fetch = time.monotonic()
                self._reset_meta_retry(channel)
            if etag:
                channel.etag = etag
            if data is not None:
                channel.apply_data(data)
            if not ok:
                self._schedule_meta_retry(channel, meta)
        except Exception as e:
            _LOGGER.error("Failed to fetch %s data: %s", channel.label, e)
            self._schedule_meta_retry(channel, meta)
        finally:
            channel.fetching = False
            pending_meta = channel.pending_meta
            channel.pending_meta = None
            if pending_meta:
                pending_seq = self._get_meta_seq(
                    pending_meta, channel.label, warn=False
                )
                if pending_seq == -1 or pending_seq > channel.seq:
                    self.hass.async_create_task(
                        self._async_handle_meta(channel, pending_meta)
                    )

    async def _async_fetch_json(
        self,
        meta: dict[str, Any],
        etag: str | None,
    ) -> tuple[dict[str, Any] | None, str | None, bool, bool]:
        """Fetch JSON data via HTTP using meta info."""
        http_port = meta.get("http_port")
        http_path = meta.get("http_path")
        token = meta.get("token")
        if not http_port or not http_path or not token:
            _LOGGER.warning("Incomplete meta for HTTP fetch: %s", meta)
            return None, etag, False, False

        url = f"http://{self.host}:{http_port}{http_path}"
        headers = {"Authorization": f"Bearer {token}"}
        if etag:
            headers["If-None-Match"] = etag

        session = async_get_clientsession(self.hass)
        async with session.get(
            url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)
        ) as resp:
            if resp.status == 304:
                return None, etag, True, True
            if resp.status >= 400:
                _LOGGER.error("HTTP fetch failed: %s status=%d", url, resp.status)
                return None, etag, False, False
            new_etag = resp.headers.get("ETag") or etag
            raw = await resp.read()
            # Decompress (the protocol gzips large bodies) and parse in one
            # executor job so neither step blocks the event loop.
            data = await self.hass.async_add_executor_job(_decompress_and_parse, raw)
            return data, new_etag, True, False

    @staticmethod
    def _format_firmware_version(info: dict[str, Any]) -> str | None:
        """Build the firmware version string shown on the device page."""
        overall = info.get("overall")
        if overall is None:
            return None
        ha_version = info.get("module", {}).get("home_assistant")
        if ha_version is not None:
            return f"{overall}.{ha_version}"
        return str(overall)

    def _device_identifier(self) -> tuple[str, str]:
        """Return the device registry identifier for this mower."""
        return (DOMAIN, self.basic_data.device_uid or self.basic_data.host)

    async def _async_adopt_serial(self, serial: str) -> None:
        """Adopt the device serial (dp_102 ``sn``) as the stable identity.

        Entries start keyed on the host/IP because the serial only becomes
        known after the first MQTT connect. Once it arrives, re-key the
        entity registry unique_ids, the device registry identifier and the
        config entry itself; the entry-update listener then reloads the
        entry so freshly created entities match the migrated registry.
        A DHCP address change can no longer orphan the registry afterwards.
        """
        entry_id = self.basic_data.entry_id
        if entry_id is None:
            return
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            return
        if entry.state is ConfigEntryState.SETUP_IN_PROGRESS:
            # A retained dp_102 typically arrives while the platforms are
            # still being set up (the hub starts before they are forwarded).
            # Migrating mid-setup re-keys the registry under the feet of the
            # entities still being added, which splits the device in two.
            # Park the serial; async_setup_entry consumes it once loaded.
            self._pending_serial = serial
            return
        stored = entry.data.get(CONF_SERIAL)
        if stored == serial:
            # Keep the runtime identity in sync for repeat dp_102 pushes.
            self.basic_data.device_uid = serial
            return
        if stored is not None:
            _LOGGER.warning(
                "Device serial changed from %s to %s (different mower at the "
                "same address?); keeping the existing registry identity",
                stored,
                serial,
            )
            return

        _LOGGER.info("Adopting device serial as the stable device identity")
        old_uid = self.basic_data.device_uid or self.basic_data.host
        old_fragment = f"terramow@{old_uid}"
        new_fragment = f"terramow@{serial}"

        entity_registry = er.async_get(self.hass)
        for reg_entry in er.async_entries_for_config_entry(entity_registry, entry_id):
            if old_fragment in reg_entry.unique_id:
                entity_registry.async_update_entity(
                    reg_entry.entity_id,
                    new_unique_id=reg_entry.unique_id.replace(
                        old_fragment, new_fragment
                    ),
                )

        device_registry = dr.async_get(self.hass)
        device_entry = async_get_entry_device(
            device_registry, (DOMAIN, old_uid), entry_id
        )
        if device_entry:
            device_registry.async_update_device(
                device_entry.id, new_identifiers={(DOMAIN, serial)}
            )

        # Updating the entry fires the registered update listener, which
        # reloads the entry; the reloaded entities then generate the
        # serial-based unique_ids that match the migrated registry entries.
        self.hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_SERIAL: serial}, unique_id=serial
        )

    async def async_adopt_pending_serial(self) -> None:
        """Run a serial adoption that arrived during entry setup."""
        serial = self._pending_serial
        self._pending_serial = None
        if not serial:
            return
        entry_id = self.basic_data.entry_id
        if entry_id is not None:
            # Scheduled at the end of async_setup_entry; eager task start
            # would otherwise run this while setup is still finishing and
            # the adoption would just park the serial again. Yield until
            # the entry has actually left SETUP_IN_PROGRESS.
            for _ in range(10):
                entry = self.hass.config_entries.async_get_entry(entry_id)
                if (
                    entry is None
                    or entry.state is not ConfigEntryState.SETUP_IN_PROGRESS
                ):
                    break
                await asyncio.sleep(0)
        await self._async_adopt_serial(serial)

    async def _async_update_device_sw_version(self, sw_version: str) -> None:
        """Asynchronously update the firmware version info in the device registry."""
        try:
            device_registry = dr.async_get(self.hass)
            device_entry = async_get_entry_device(
                device_registry, self._device_identifier(), self.basic_data.entry_id
            )
            if device_entry and device_entry.sw_version != sw_version:
                device_registry.async_update_device(
                    device_entry.id, sw_version=sw_version
                )
                _LOGGER.info(
                    "Device registry updated with firmware version: %s", sw_version
                )
        except Exception as e:
            _LOGGER.error("Error updating device firmware version: %s", e)

    async def _async_update_device_model(self, model_name: str) -> None:
        """Asynchronously update the model info in the device registry."""
        try:
            device_registry = dr.async_get(self.hass)

            # Look up the device and update its model info
            device_entry = async_get_entry_device(
                device_registry, self._device_identifier(), self.basic_data.entry_id
            )
            if device_entry:
                device_registry.async_update_device(device_entry.id, model=model_name)
                _LOGGER.info("Device registry updated with new model: %s", model_name)
            else:
                _LOGGER.warning("Device not found in registry for update")
        except Exception as e:
            _LOGGER.error("Error updating device registry: %s", e)

    def _handle_model_name(self, payload: str) -> None:
        """Handle device model name message."""
        try:
            # The payload is directly the model name string
            model_name = payload.strip()
            if model_name:
                old_model = self.device_model
                self.device_model = model_name
                _LOGGER.info("Device model updated: %s -> %s", old_model, model_name)

                self._dispatch(self._async_update_device_model, model_name)

                # Notify entities to refresh (e.g. the model in device_info)
                self._notify_state_listeners()
            else:
                _LOGGER.warning("Received empty model name, keeping default")
        except Exception as e:
            _LOGGER.error("Error handling model name: %s", e)

    @property
    def map_info(self) -> dict[str, Any]:
        """Get current map info."""
        return self._map_info

    @property
    def map_data(self) -> dict[str, Any]:
        """Get HTTP-fetched map data."""
        return self._map_data

    @property
    def map_integrity_state(self) -> dict[str, Any]:
        """Latest bounded comparison of live map geometry (issue #314)."""
        return dict(self._map_integrity_state)

    @property
    def path_data(self) -> dict[str, Any]:
        """Get HTTP-fetched path data."""
        return self._path_data

    @property
    def history_path_data(self) -> dict[str, Any]:
        """Get HTTP-fetched history path data."""
        return self._history_path_data

    @property
    def session_path_segments(self) -> list[list[dict[str, Any]]]:
        """Archived mow-track segments of the running session (issue #214).

        Filled when the firmware resets the realtime path mid-session (a
        recharge dock); cleared when the session completes/aborts, a new
        session starts, or the map changes.
        """
        return self._session_path_segments

    @property
    def pose(self) -> dict[str, Any]:
        """Get current pose data."""
        return self._pose

    @property
    def safety_breach_state(self) -> dict[str, Any]:
        """Return bounded derived safety state from live reported geometry."""
        live = (
            list(self._safety_active.values())
            if self._safety_previous is not None
            and time.monotonic() - self._safety_previous[1] <= SAFETY_WARNING_TIMEOUT
            else []
        )
        status = (
            "breach"
            if live
            else "indeterminate"
            if self._safety_indeterminate
            else "clear"
            if self._safety_previous is not None
            else "unknown"
        )
        return {
            "status": status,
            "map_id": self._safety_map_id,
            "active": [dict(item) for item in live],
            "history": [dict(item) for item in self._safety_history],
        }

    @property
    def global_params(self) -> dict[str, Any]:
        """Get current global parameters from dp_155."""
        return self._global_params

    @property
    def map_status(self) -> dict[str, Any]:
        """Get current map status from dp_117."""
        return self._map_status

    @property
    def current_work_data(self) -> dict[str, Any]:
        """Get current work data from dp_113."""
        return self._current_work_data

    @property
    def statistics_data(self) -> dict[str, Any]:
        """Get statistics data from dp_124."""
        return self._statistics_data

    @property
    def base_station_time(self) -> dict[str, Any]:
        """Get base station time from dp_125."""
        return self._base_station_time

    @property
    def blade_time(self) -> dict[str, Any]:
        """Get blade time from dp_126."""
        return self._blade_time

    @property
    def schedule_data(self) -> dict[str, Any]:
        """Get schedule data from dp_138."""
        return self._schedule_data

    @property
    def battery_status(self) -> dict[str, Any]:
        """Get current battery status from dp_108."""
        return self._battery_status

    @property
    def battery_level(self) -> int | None:
        """Get the current battery percentage from dp_8."""
        return self._battery_level

    @property
    def battery_health_metrics(self) -> dict[str, Any]:
        """Measured battery/charge rates with evidence and confidence."""
        return self._battery_health.metrics(
            map_id=self._map_data.get("id"),
            settings=self._global_params,
            now=dt_util.utcnow().timestamp(),
        )

    @property
    def firmware_version_name(self) -> str | None:
        """Get the real firmware version (dp_102 ``version``), e.g. '9.9.210'."""
        version = self._robot_info.get("version")
        return version if isinstance(version, str) and version else None

    @property
    def robot_info(self) -> dict[str, Any]:
        """Get a copy of the latest raw dp_102 device/network info payload."""
        return dict(self._robot_info)

    @property
    def component_versions(self) -> dict[str, Any]:
        """Get the per-component firmware versions (dp_129)."""
        return self._component_versions

    @property
    def error_list(self) -> list[Any]:
        """Get the active-error list (dp_116, undocumented)."""
        return self._error_list

    @property
    def active_error_code(self) -> int | None:
        """Get the latest-error code (dp_115, undocumented)."""
        return self._active_error_code

    @property
    def event_list(self) -> list[Any]:
        """Get the event log (dp_123, undocumented)."""
        return self._event_list

    @property
    def cellular_info(self) -> dict[str, Any]:
        """Get the cellular/4G modem info (dp_135, undocumented)."""
        return self._cellular_info

    @property
    def environment_info(self) -> dict[str, Any]:
        """Get the environment/status info (dp_152, undocumented)."""
        return self._environment_info

    @property
    def mission_preflight_catalog(self) -> dict[str, dict[str, Any]]:
        """Estimates for observed exact zone sets on the current live map."""
        groups = {
            tuple(record["region_ids"])
            for record in self._mission_preflight.records
            if isinstance(record.get("region_ids"), list)
        }
        result: dict[str, dict[str, Any]] = {}
        now = dt_util.now()
        for group in sorted(groups):
            ids = list(group)
            result[",".join(str(region_id) for region_id in ids)] = (
                self._mission_preflight.estimate(
                    region_ids=ids,
                    map_id=self._map_data.get("id"),
                    geometry=zone_geometry_signature(self._map_data, ids),
                    settings=self._global_params,
                    battery_level=self._battery_level,
                    sunset=self._environment_info.get("sunset"),
                    now=now,
                )
            )
        return result

    @property
    def weather_info(self) -> dict[str, Any]:
        """Get the extreme-weather warning info (dp_157, undocumented)."""
        return self._weather_info

    @property
    def operating_modes(self) -> dict[str, Any]:
        """Get the operating-mode triple (dp_154, undocumented)."""
        return self._operating_modes

    @property
    def full_schedule(self) -> dict[str, Any]:
        """Get the full weekly schedule list (dp_122, undocumented)."""
        return self._full_schedule

    @property
    def state_flag_134(self) -> dict[str, Any]:
        """Get the undecoded binary flag payload (dp_134, undocumented)."""
        return self._state_flag_134

    @property
    def map_save_progress(self) -> dict[str, Any]:
        """Get the map-save / upload progress payload (dp_118, undocumented)."""
        return self._map_save_progress

    @property
    def wifi_signal(self) -> int | None:
        """Get the mower-side Wi-Fi signal strength in percent (dp_109)."""
        return self._wifi_signal

    def _map_save_finished(self) -> bool:
        """Whether the current SAVING_MAP episode should read as completed.

        The firmware leaves ``sub_mission=SAVING_MAP`` / ``state=RUNNING`` set
        after it has docked and finished uploading the map, never clearing it
        until the next mow (issue #142). Treat the save as done once the upload
        progress reaches 100 %, or after ``MAP_SAVE_DISPLAY_TIMEOUT`` as a
        fallback when the progress signal is missing or stalls, so the display
        returns to idle on its own instead of looking busy for hours.
        """
        if self.sub_mission != SubMission.SUB_MISSION_SAVING_MAP:
            return False
        progress = self._map_save_progress.get("int_value")
        if (
            isinstance(progress, int)
            and not isinstance(progress, bool)
            and progress >= 100
        ):
            return True
        started = self._map_save_started_at
        return (
            started is not None
            and time.monotonic() - started >= MAP_SAVE_DISPLAY_TIMEOUT
        )

    @property
    def display_sub_mission(self) -> SubMission:
        """Sub-mission for display, decayed to idle after a finished map save.

        Mirrors the raw ``sub_mission`` except while the firmware is holding a
        stale SAVING_MAP after the save has actually completed (issue #142).
        """
        if self._map_save_finished():
            return SubMission.SUB_MISSION_IDLE
        return self.sub_mission

    @property
    def display_mission_state(self) -> MissionState:
        """Mission state for display, decayed to idle after a finished map save.

        Mirrors the raw ``mission_state`` except while the firmware is holding a
        stale RUNNING after the map save has completed (issue #142).
        """
        if self._map_save_finished():
            return MissionState.MISSION_STATE_IDLE
        return self.mission_state

    @property
    def active_mission(self) -> Mission:
        """Session-level mow job, held across a mid-session dock (follow-up #142).

        Reports the active mow mission while the mower works and keeps reporting
        it across a mid-session return to the dock — where the firmware resets
        the raw ``mission`` to IDLE even though the lawn isn't finished — until
        the job completes/aborts, a new mission starts, or the safety timeout
        (``ACTIVE_MISSION_DISPLAY_TIMEOUT``) elapses. Returns MISSION_IDLE when
        there is no active session. The raw ``mission`` property is deliberately
        left untouched, so the diagnostic ``mission`` sensor still mirrors the
        device exactly; this is a separate, additive view.
        """
        if self._active_mow_mission is None:
            return Mission.MISSION_IDLE
        idle_since = self._active_mow_idle_since
        if (
            idle_since is not None
            and time.monotonic() - idle_since >= ACTIVE_MISSION_DISPLAY_TIMEOUT
        ):
            return Mission.MISSION_IDLE
        return self._active_mow_mission

    @property
    def session_outcome(self) -> str | None:
        """How the last mow session ended: "completed", "aborted" or None.

        Derived state (see the AGENTS.md contract): latched from the dp_107
        COMPLETE/ABORT frame that ends a mow session, with the device's own
        dp_113 ``is_completed`` flag as a fallback (covers an HA restart
        after the session finished). None while a session is running or
        docked mid-session, and cleared the moment a new session starts.
        Drives the session sensors' snap-to-100 %/reset-to-0 behaviour and
        the map card's job chip (issues #204/#207).
        """
        if self._session_outcome is not None:
            return self._session_outcome
        if self._active_mow_mission is not None:
            # A session is running (or docked mid-session): any is_completed
            # in dp_113 belongs to an older job snapshot.
            return None
        work = self._current_work_data
        if isinstance(work, dict) and work.get("is_completed") is True:
            return "completed"
        return None

    @property
    def advanced_settings(self) -> dict[str, Any]:
        """Get the advanced settings block (dp_150, undocumented)."""
        return self._advanced_settings

    @property
    def is_robot_navi_located(self) -> bool | None:
        """Get whether the robot is navigation-located (from dp_107)."""
        return self._is_robot_navi_located

    @property
    def is_upgrading(self) -> bool | None:
        """Get whether the robot is upgrading firmware (from dp_107)."""
        return self._is_upgrading

    @property
    def is_firmware_reboot_expected(self) -> bool:
        """Whether a lost connection is the reboot that ends a firmware install.

        Derived, not reported: true while the MQTT connection is down, the last
        dp_107 said ``is_upgrading``, and that upgrade was announced less than
        ``FIRMWARE_UPGRADE_REBOOT_GRACE`` ago. Clears when the device reports
        ``is_upgrading`` false (normally in the first push after the reboot) or
        when the grace window lapses (issue #208).
        """
        return (
            self.connection_error
            and self._upgrading_since is not None
            and time.monotonic() - self._upgrading_since < FIRMWARE_UPGRADE_REBOOT_GRACE
        )

    @property
    def power_mode(self) -> str | None:
        """Get current power mode from dp_107."""
        return self._power_mode

    @property
    def task_status(self) -> dict[str, Any]:
        """Get current task status raw payload from dp_107."""
        return self._task_status

    @property
    def has_error(self) -> bool:
        """Return whether the robot currently reports a fault (dp_107)."""
        return bool(self._task_status.get("has_error", False))

    @property
    def active_error_codes(self) -> list[int]:
        """Integer error codes from the dp_116 active-error list (best-effort).

        Entries are parsed defensively: the list is undocumented, so anything
        that is not a ``{"code": int}`` mapping is skipped rather than trusted.
        """
        return _error_codes(self._error_list)

    @property
    def fault_snapshot_codes(self) -> frozenset[int] | None:
        """Error codes of the last complete dp_116 list on this connection.

        Same source as ``active_error_codes`` but tracks *whether* the list is
        current: it is ``None`` until the first dp_116 report after each
        (re)connect and is cleared again when the connection drops, so alarm
        entities show unknown instead of carrying a fault (or an all-clear)
        over from an earlier connection. Only the complete list counts — the
        dp_115 newest-fault code and the dp_123 event log never set it.
        """
        return self._fault_snapshot_codes

    @property
    def mission_status_reported(self) -> bool:
        """Whether a dp_107 mission report arrived on the current connection.

        Derived from the raw dp_107 stream: ``False`` until the first report
        after each (re)connect (normally the broker's retained replay) and
        reset when the connection drops. Together with ``fault_snapshot_codes``
        it tells the event entity when the hub holds a complete, current
        picture of the mower instead of start-up defaults.
        """
        return self._mission_status_reported

    @property
    def has_active_error(self) -> bool:
        """Whether the mower reports a fault via either error signal.

        The dp_107 ``has_error`` flag and the dp_116 ``error_list`` are
        independent: some faults (e.g. "cannot find the base station",
        issue #171) populate only the error list while ``has_error`` stays
        false, so surfacing a problem must consider both.
        """
        return self.has_error or bool(self._error_list)

    @property
    def back_to_station_reason(self) -> str | None:
        """Return the raw back_to_station_reason enum string from dp_107."""
        return self._task_status.get("back_to_station_reason")

    @property
    def is_saving_data(self) -> bool:
        """Return whether the robot is saving data (dp_107).

        While true the robot may not respond to operation commands.
        """
        return bool(self._task_status.get("is_saving_data", False))

    @property
    def is_data_conversion_in_progress(self) -> bool:
        """Return whether a data compatibility conversion is running (dp_107)."""
        return bool(self._task_status.get("is_data_conversion_in_progress", False))

    @property
    def compatibility_status(self) -> str:
        """Return current compatibility status."""
        return self.basic_data.compatibility_status

    @property
    def compatibility_message(self) -> str:
        """Return current compatibility message."""
        return self.basic_data.get_compatibility_message()

    @property
    def firmware_version_info(self) -> dict[str, Any]:
        """Return firmware version information."""
        return self.basic_data.firmware_version or {}

    def _confirm_counter_reset(self, dp_id: int, data: Any) -> None:
        """Complete a pending counter reset once the counter reports zero."""
        waiter = self._counter_reset_waiters.get(dp_id)
        if (
            waiter is not None
            and not waiter.done()
            and isinstance(data, dict)
            and data.get("int_value") == 0
        ):
            waiter.set_result(None)

    async def async_reset_maintenance_counter(self, dp_id: int) -> None:
        """Reset a maintenance counter (dp_125/dp_126) and await the zero report.

        These data points have no command reply (no seq/ret): the mower resets
        its counter when it receives ``int_value: 0`` and then reports the new
        value. That report is the confirmation; without it within
        ``COMMAND_REPLY_TIMEOUT`` the reset is reported as unconfirmed instead
        of silently succeeding.
        """
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._counter_reset_waiters[dp_id] = waiter
        try:
            self.publish_data_point(dp_id, {"int_value": 0})
            try:
                await asyncio.wait_for(waiter, COMMAND_REPLY_TIMEOUT)
            except TimeoutError as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="maintenance_reset_unconfirmed",
                ) from err
        finally:
            if self._counter_reset_waiters.get(dp_id) is waiter:
                del self._counter_reset_waiters[dp_id]
            waiter.cancel()

    def publish_data_point(self, dp_id: int, data: dict[str, Any]) -> None:
        """Publish a command/data payload to a device data point.

        Commands are sent at QoS 1 so a brief reconnect buffers them instead of
        dropping them. If the MQTT client is missing or disconnected, or the
        publish is not accepted, raise ``HomeAssistantError`` so a service
        call surfaces the failure instead of silently reporting success — the
        mower would otherwise keep mowing while ``dock``/``pause`` "succeed".

        Only the synchronous command path (lawn_mower/button/select/number/
        switch service calls) lets this propagate; the background callers,
        ``_request_compatibility_info``/``_request_full_schedule`` in the
        connection task, wrap this in their own ``try/except`` so a raised
        error never kills the runner.
        """
        topic = f"data_point/{dp_id}/app"
        _LOGGER.debug("Publishing data to topic %s: %s", topic, data)
        payload = json.dumps(data)
        client = self.mqtt_client
        if client is None or not client.is_connected():
            _LOGGER.error("Cannot publish to %s: MQTT client not connected", topic)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_not_delivered",
            )
        info = client.publish(topic, payload, qos=1)
        if info.rc != _MQTT_ERR_SUCCESS:
            _LOGGER.error("MQTT publish to %s failed with rc=%s", topic, info.rc)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_not_delivered",
            )

    def get_cmd_seq(self) -> int:
        """Generate a new command sequence number (thread-safe)."""
        with self._cmd_seq_lock:
            self.cmd_seq += 1
            return self.cmd_seq

    def _plan_start_mowing(self) -> PlannedCommand | None:
        """Pick start_mowing's command, resuming a paused/station-waiting job.

        Applies the command rate limiter; ``None`` means nothing to send.
        """
        self._ensure_command_allowed()

        if self.mission in MOW_MISSIONS:
            if self.sub_mission == SubMission.SUB_MISSION_FLEXIBLE_STATION_WAIT:
                _LOGGER.info("SubMissionWaitInStation resume mow")
                return self._resume_mow_command()
            if self.mission_state == MissionState.MISSION_STATE_RUNNING:
                _LOGGER.info("Now is mowing, can not start mow again")
            elif self.mission_state == MissionState.MISSION_STATE_PAUSE:
                _LOGGER.info("Mission paused, resume mow")
                return self._resume_mow_command()
            return None
        _LOGGER.info("START CLEAN : Sending start command")
        return self._global_clean_command()

    def _plan_pause(self) -> PlannedCommand | None:
        """Pick pause's command; ``None`` when the job can't be paused."""
        self._ensure_command_allowed()

        if (
            self.mission in MOW_MISSIONS
            and self.sub_mission == SubMission.SUB_MISSION_FLEXIBLE_STATION_WAIT
        ):
            _LOGGER.info("SubMissionWaitInStation, now is not ok to pause mow")
            return None
        if self.mission_state == MissionState.MISSION_STATE_RUNNING:
            _LOGGER.info("PAUSE CLEAN : Sending pause command")
            return self._pause_command()
        if self.mission_state == MissionState.MISSION_STATE_PAUSE:
            _LOGGER.info("Now is paused, can not pause mow again")
        return None

    def _plan_dock(self) -> PlannedCommand | None:
        """Pick dock's command, resuming a paused return-to-station."""
        self._ensure_command_allowed()

        if self.mission in RECHARGE_MISSIONS:
            if self.mission_state == MissionState.MISSION_STATE_RUNNING:
                _LOGGER.info("Now is not ok to start recharge")
            elif self.mission_state == MissionState.MISSION_STATE_PAUSE:
                _LOGGER.info("ResumeRecharge : Resuming recharge")
                # Resuming recharge is equivalent to resuming mowing
                return self._resume_mow_command()
            return None
        _LOGGER.info("StartRecharge : Sending recharge command")
        return self._return_command()

    def _publish_planned(self, planned: PlannedCommand | None) -> None:
        """Send a planned command fire-and-forget."""
        if planned is not None:
            self.publish_data_point(*planned)

    async def _async_publish_planned(self, planned: PlannedCommand | None) -> None:
        """Send a planned command and wait for the device's reply.

        A rejection raises ``HomeAssistantError``; no reply within
        ``COMMAND_REPLY_TIMEOUT`` keeps the optimistic semantics.
        """
        if planned is not None:
            await self.async_publish_with_ack(*planned, timeout=COMMAND_REPLY_TIMEOUT)

    def start_mowing(self) -> None:
        """Start mowing, resuming a paused or station-waiting job."""
        self._publish_planned(self._plan_start_mowing())

    async def async_start_mowing(self) -> None:
        """Confirmed variant of :meth:`start_mowing`."""
        await self._async_publish_planned(self._plan_start_mowing())

    def pause(self) -> None:
        """Pause the running job."""
        self._publish_planned(self._plan_pause())

    async def async_pause(self) -> None:
        """Confirmed variant of :meth:`pause`."""
        await self._async_publish_planned(self._plan_pause())

    def dock(self) -> None:
        """Send the mower back to the base station."""
        self._publish_planned(self._plan_dock())

    async def async_dock(self) -> None:
        """Confirmed variant of :meth:`dock`."""
        await self._async_publish_planned(self._plan_dock())

    def _global_clean_command(self) -> PlannedCommand:
        """dp_103 command starting a normal (global) mow."""
        return 103, {
            "seq": self.get_cmd_seq(),
            "mode": "START_MODE_GLOBAL_CLEAN",
            "global_clean": {"restart": False},
        }

    def _build_select_region_command(self, region_ids: list[int]) -> dict[str, Any]:
        """Build the dp_103 selective-mow command payload.

        Uses the device's *outbound* command schema (``select_region_clean`` /
        ``region_ids``) -- the same one ``select.py`` sends and the firmware
        actually acts on. This is deliberately different from the *inbound*
        ``clean_info.select_region`` / ``region_id`` the mower reports back:
        sending those inbound names got the dp_103 acked but silently ignored,
        so the map card's tap-to-mow was confirmed yet never started (#140).
        """
        return {
            "seq": self.get_cmd_seq(),
            "mode": "START_MODE_SELECT_REGION_CLEAN",
            "select_region_clean": {"region_ids": list(region_ids)},
        }

    def start_select_region_clean(self, region_ids: list[int]) -> None:
        """Start mowing for the specified sub-region IDs (fire-and-forget)."""
        if not region_ids:
            _LOGGER.warning("start_select_region_clean called with empty region_ids")
            return
        self._ensure_command_allowed()
        _LOGGER.info("START SELECT REGION CLEAN: regions=%s", region_ids)
        self.publish_data_point(103, self._build_select_region_command(region_ids))

    async def async_start_select_region_clean(self, region_ids: list[int]) -> None:
        """Start a selective mow and wait for the device's reply.

        The confirmed variant of :meth:`start_select_region_clean`, used by
        the ``terramow.start_select_region`` service (and through it the map
        card's tap-to-mow flow) so a rejection reaches the caller instead of
        silently succeeding.
        """
        if not region_ids:
            _LOGGER.warning("start_select_region_clean called with empty region_ids")
            return
        self._ensure_command_allowed()
        _LOGGER.info("START SELECT REGION CLEAN (confirmed): regions=%s", region_ids)
        await self.async_publish_with_ack(
            103,
            self._build_select_region_command(region_ids),
            timeout=COMMAND_REPLY_TIMEOUT,
        )
        self._mission_preflight.begin(
            region_ids=region_ids,
            map_id=self._map_data.get("id"),
            geometry=zone_geometry_signature(self._map_data, region_ids),
            settings=self._global_params,
            battery_level=self._battery_level,
            charger_connected=self._preflight_charger_connected(),
            now=dt_util.utcnow().timestamp(),
        )

    @property
    def control_module_version(self) -> int | None:
        """dp_127 ``module.control`` version, or None when not (validly) reported."""
        return self._module_version("control")

    def _module_version(self, name: str) -> int | None:
        """dp_127 ``module.<name>`` version, or None when not (validly) reported."""
        module = self.firmware_version_info.get("module")
        raw = module.get(name) if isinstance(module, dict) else None
        if isinstance(raw, bool):
            return None
        if isinstance(raw, int):
            return raw
        if isinstance(raw, str):
            try:
                return int(raw)
            except ValueError:
                return None
        return None

    def _plan_edge_trim(self) -> PlannedCommand:
        """dp_103 command starting edge-trim mowing (rate-limited).

        Firmware whose control module is known to predate edge trimming is
        rejected up front instead of being sent a start mode it ignores; an
        unreported control version keeps the command allowed.
        """
        control_version = self.control_module_version
        if (
            control_version is not None
            and control_version < MIN_EDGE_TRIM_CONTROL_VERSION
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="edge_trim_unsupported_firmware",
                translation_placeholders={"control_version": str(control_version)},
            )
        self._ensure_command_allowed()

        _LOGGER.info("START EDGE TRIM : Sending edge trim command")
        return 103, {"seq": self.get_cmd_seq(), "mode": "START_MODE_EDGE_TRIM_CLEAN"}

    def start_edge_trim(self) -> None:
        """Start edge-trim mowing (fire-and-forget)."""
        self._publish_planned(self._plan_edge_trim())

    async def async_start_edge_trim(self) -> None:
        """Confirmed variant of :meth:`start_edge_trim`."""
        await self._async_publish_planned(self._plan_edge_trim())

    def _resume_mow_command(self) -> PlannedCommand:
        """dp_106 resume command (also resumes a paused recharge)."""
        return 106, {"seq": self.get_cmd_seq()}

    def _pause_command(self) -> PlannedCommand:
        """dp_105 pause command."""
        return 105, {"seq": self.get_cmd_seq()}

    def _return_command(self) -> PlannedCommand:
        """dp_103 command sending the mower back to the station."""
        return 103, {"seq": self.get_cmd_seq(), "mode": "START_MODE_RETURN"}

    def _request_compatibility_info(self) -> None:
        """Request version compatibility information."""
        try:
            _LOGGER.info("Requesting version compatibility information")
            # Send an empty request to obtain the compatibility information
            request_data = {"seq": self.get_cmd_seq()}
            self.publish_data_point(COMPATIBILITY_INFO_DP, request_data)
        except Exception as e:
            _LOGGER.error("Failed to request version compatibility information: %s", e)

    def _request_full_schedule(self) -> None:
        """Request the full weekly schedule (dp_122 GET).

        Mirrors ``_request_compatibility_info``: a read-only query the device
        answers with its schedule list. Wrapped so a failure never kills the
        MQTT connection task.
        """
        try:
            _LOGGER.info("Requesting full weekly schedule")
            request_data = {
                "cmd_type": "SCHEDULE_CMD_TYPE_GET",
                "seq": self.get_cmd_seq(),
            }
            self.publish_data_point(122, request_data)
        except Exception as e:
            _LOGGER.error("Failed to request full weekly schedule: %s", e)
