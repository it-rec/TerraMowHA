# TerraMow Integration Architecture

Maintainer-facing notes on the *internals* of the `terramow` custom integration
(`custom_components/terramow/`). It explains how the Python code is wired
together — the hub, the threading model, the data-point catalog, the map/path
pipeline and the config-entry lifecycle.

For the **on-the-wire protocol** (MQTT topics, data-point payloads, the map/path
HTTP capability, the `model/name` topic) see the protocol reference instead:

- [`docs/en/developers.md`](./en/developers.md) — MQTT topics, special topics, map JSON schema
- [`docs/en/developers/`](./en/developers/) — per-data-point and map/path capability docs

This document deliberately does **not** re-describe payload formats; it documents
how the integration *consumes* them.

## 1. Overview

TerraMow is a `local_push`, `device`-type integration (`manifest.json`,
`quality_scale: platinum`). A single config entry represents one mower reached
over its built-in, unauthenticated MQTT broker on port 1883 (username
`terramow`, password = the app pairing password). All protocol state lives in a
single **hub** object (`hub.TerraMowHub`); the 11 entity platforms are thin
read/command surfaces over that hub. Because the device pushes state, entities
refresh reactively (via callbacks) rather than by polling — every platform sets
`PARALLEL_UPDATES = 0`.

The 14 platforms (`__init__.PLATFORMS`): `lawn_mower`, `sensor`,
`binary_sensor`, `select`, `number`, `camera`, `image`, `update`, `button`,
`switch`, `device_tracker`, `event`, `calendar`, `todo`. The device tracker
only creates an entity when a GPS anchor is configured in the options.

## 2. Component map

| Module | Purpose |
| --- | --- |
| `__init__.py` | Config-entry setup/unload, `TerraMowBasicData`/`TerraMowConfigEntry`, device-id migration, version-compatibility logic, shared `start_select_region` service |
| `hub.py` | `TerraMowHub` — owns the aiomqtt connection task, all dp caches, map/path HTTP fetching, command helpers, enums (`Mission`, `SubMission`, `MissionState`, …) |
| `entity.py` | `TerraMowEntity` base — shared `device_info`, `unique_id` scheme, default `available` |
| `entity_utils.py` | Thread-safe state helpers (`safe_write_ha_state`, `safe_schedule_update_ha_state`) and `PushUpdateMixin` |
| `config_flow.py` | User/zeroconf/reauth/reconfigure flows, options (map resolution, theme, coverage, assume-job-complete), `validate_input`, `CannotConnect`/`InvalidAuth` |
| `const.py` | `DOMAIN`, MQTT constants, topic names, version thresholds, enum-token helpers (`to_ha_enum_state`/`to_device_enum`), map-resolution options |
| `diagnostics.py` | Redacted config-entry diagnostics dump (compatibility, device, cached state) |
| `issues.py` | Repair issues: firmware compatibility + blade/base-station maintenance |
| `error_codes.py` | Community-sourced error-code catalog (`describe_error`) turning device fault codes into readable text; backs the **Fault** sensor and the card's fault pins |
| `lawn_mower.py` | `LawnMowerEntity` — maps hub mission state to `LawnMowerActivity`, forwards start/pause/dock |
| `sensor.py` | ~25 sensors (battery, statistics, session, maintenance, mission enums, pose, version) + imports map sensors |
| `map_sensor.py` | Map-derived sensors (`map_status`, `map_area`, `clean_mode`); added by the `sensor` platform, not its own platform |
| `zone_sensor.py` | One "last mowed" timestamp sensor per map sub-region, created from the map callback (zones only exist once the map arrives); also added by the `sensor` platform |
| `binary_sensor.py` | Charging, navigation-located, upgrading, power switch, problem, rain, map-status and task-status binary sensors |
| `select.py` | Zone select, mow-speed, blade-speed, main-direction mode, high-grass edge-trim mode (map-level, dp_120 map edit, gated on dp_127 `module.high_grass_edge_trim >= 3`) |
| `number.py` | Mow height/spacing, edge-cutting distance, main-direction angles/interval (all dp_155 writers) |
| `camera.py` | `TerraMowMapCamera` — entity plumbing for the PNG map: callbacks, caching, attributes; two variants (normal + clean-mode). Delegates all drawing to a `MapRenderer` |
| `image.py` | `MowReportImage` — the last finished session frozen as a PNG: the map with that session's coverage plus a summary ribbon, rendered once per session from the hub's snapshot |
| `device_tracker.py` | `TerraMowDeviceTracker` — projects the map-frame pose onto latitude/longitude via the configured anchor (base-station coordinates + map bearing); throttled to 1 m / 10 s |
| `map_scene.py` | Protocol/geometry layer — pure functions coercing the `ha_map_v1` / `ha_path_v1` dicts into points, polygons and paths, simplifying polylines, and assembling a drawable scene plus render metadata. No PIL |
| `passage_reliability.py` | Deterministic zone/passage graph plus bounded unambiguous traversal, retreat and nearby-fault evidence |
| `map_safety.py` | Pure pose-versus-map safety checks for observed no-go entry, allowed-boundary exit and true virtual-wall crossing |
| `map_integrity.py` | Pure map-integrity layer — extracts JSON-safe snapshots from renderer-supported geometry and compares polygons/lines independent of ordering with a documented coordinate tolerance |
| `battery_health.py` | Pure bounded aggregator for measured discharge efficiency, 20–80% charge windows, interrupted charges and mower-relative trends |
| `mission_preflight.py` | Pure bounded performance history and estimates for exact integration-started selective zone sets |
| `zone_planner.py` | Pure deterministic due-zone policy planner with explicit decisions for unknown, disabled, manual-only, removed and renamed zones |
| `map_render.py` | PIL layer — theme palettes, layout constants, font/placeholder caches and the `MapRenderer` that draws a `map_scene` scene into the final PNG. No HA plumbing |
| `map_strings.py` | Localized HUD labels baked into the rendered PNG. They cannot live in `strings.json` (hassfest rejects unknown translation categories), so this in-code table is selected by the HA UI language, with English as the complete fallback |
| `update.py` | Read-only firmware `UpdateEntity` — real version from dp_102, `in_progress` from dp_107 `is_upgrading`, component versions from dp_129 |
| `button.py` | Edge-trim start, reset blade timer (dp_126←0), reset base-station timer (dp_125←0); resets go through `hub.async_reset_maintenance_counter`, which awaits the mower's zero report as confirmation (no seq/ret on these dps) and raises `maintenance_reset_unconfirmed` after `COMMAND_REPLY_TIMEOUT` |
| `switch.py` | Thorough-corner-cutting toggle (map-level, dp_120 map edit `MAP_EDIT_COMMAND_SET_THOROUGH_CORNER_CUTTING`, reply-matched by `seq`/`code`, gated on dp_127 `module.thorough_corner_cutting >= 2`); schedule master switch and seven weekday switches (dp_122 `SET_GLOBAL_DISABLED` / `SET_DISABLED_WEEK_DAYS`, reply-matched and GET-confirmed, gated on dp_127 `module.schedule >= 2`) |
| `event.py` | Fires HA events on mission phase transitions (started/paused/returning/docked/completed/error); never for replayed state — nothing is compared until the current connection delivered dp_107 (`hub.mission_status_reported`) and a dp_116 snapshot (`hub.fault_snapshot_codes`), the first complete picture only sets the baseline, and the baseline survives reconnects |
| `calendar.py` | Schedule calendar — full weekly slots (dp_122) when available, else the next scheduled mow (dp_138); create/update/delete events map to dp_122 `ADD`/`MODIFY`/`DELETE` (time-slot mode, whole-series edits only) |
| `todo.py` | `MaintenanceTodoList` — the blade / base-station counters as a generated todo list; completing an item resets the counter (dp_126 / dp_125 ← 0) through the same confirmed `async_reset_maintenance_counter` path as the buttons |
| `intent.py` | The Assist `TerraMowMowZone` intent: folds a spoken zone name (case/accents/punctuation) against the map's sub-region names and starts a selective mow; refuses on unknown or ambiguous names |
| `map_card.py` | Interactive map card backend: serves `frontend/terramow-map-card.js` (auto-loaded via `frontend.add_extra_js_url`) and the `terramow/map/subscribe` WebSocket feed pushing the `build_scene` geometry + display robot pose to subscribed cards; also resolves the maintenance counter/reset entity ids of the subscribed device from the entity registry (`build_maintenance_payload`), since entity ids differ per install |
| `frontend/terramow-map-card.js` | The Lovelace card: canvas vector renderer (pan/zoom/fit, theme-aware), live robot marker, tap-to-mow zone selection calling `terramow.start_select_region`, collapsible legend and maintenance panel |

## 3. Config-entry lifecycle

`TerraMowConfigEntry = ConfigEntry[TerraMowBasicData]` — the live integration
state is carried in `entry.runtime_data`, not `hass.data`.

`async_setup_entry` (`__init__.py`):

1. **Device-identifier migration** — renames a legacy device identifier tuple
   `('TerraMowLanwMower', host)` (typo) to `('TerraMowLawnMower', host)`,
   skipping if a device with the new id already exists.
2. **Credential validation** — `validate_input()` opens a throwaway MQTT
   connection. `InvalidAuth` → `ConfigEntryAuthFailed` (triggers reauth);
   `CannotConnect` → `ConfigEntryNotReady` (HA retries setup later).
3. Builds `TerraMowBasicData(host, password, entry_id=…)` and assigns
   `entry.runtime_data`. HA clears `runtime_data` automatically on unload.
4. Creates and **starts the hub before forwarding platforms** so every entity
   can register callbacks in its `async_added_to_hass` regardless of platform
   load order. `TerraMowHub.__init__` sets `basic_data.lawn_mower = self` (the
   attribute keeps its historical name — entities reach the hub through
   `basic_data.lawn_mower`).
5. `async_forward_entry_setups(entry, PLATFORMS)`, then registers an update
   listener (`_async_options_updated` reloads the entry on options change) and
   the Assist intent (idempotent across entries).

`async_setup` calls `_async_register_services` once per Home Assistant start.
It registers the domain-level actions (`start_select_region`, `add_schedule`,
`delete_schedule`, `plan_due_zones`, `start_due_zones`) **independent of any
config entry**, so they exist while an entry retries setup (mower offline) or
reloads. Without that, Home Assistant flags automations that use them with an
"unknown action" repair. All of them are entity services that accept entity,
device and area targets (`cv.make_entity_service_schema`); device/area targets
and `entity_id: all` expand to TerraMow `lawn_mower` entities only, while
explicitly named entities must be TerraMow entities. Each target resolves via
the entity registry to a loaded `runtime_data` with a ready `lawn_mower`
(one call per mower, however many of its entities are named). Permissions
follow Home Assistant's entity services (`_async_control_check`): calls without
a user and administrators are unrestricted; other users need control permission
for every targeted entity and for the mower it resolves to, otherwise the call
is rejected with `Unauthorized` before anything is sent. `entity_id: all`
reaches only the mowers the user may control. For
`start_select_region`, zone IDs must be non-negative whole numbers (`zone_id`
rejects booleans and floats instead of truncating), are de-duplicated, and are
checked against every target's current map (`hub.current_zone_ids`) before
anything is sent (`no_zones` / `unknown_zones`). The handler then awaits
`basic_data.lawn_mower.async_start_select_region_clean()` — the confirmed
variant that waits for the device's reply and raises a translated
`command_rejected` error on a non-zero code (a missing reply falls back to
optimistic success after `COMMAND_REPLY_TIMEOUT`). Replies arrive as
`{seq, ret}` on the command's own data point (dp_103 start/return, dp_105
pause, dp_106 resume — `COMMAND_REPLY_DPS`) or as a dp_119 `code`; the
lawn-mower start/pause/dock actions and the edge-trim button use the same
confirmed path (`hub.async_start_mowing` / `async_pause` / `async_dock` /
`async_start_edge_trim`). Edge trim is rejected up front with a translated
`edge_trim_unsupported_firmware` validation error when dp_127 reports a
`module.control` version below `MIN_EDGE_TRIM_CONTROL_VERSION` (8, per the
vendor integration); an unreported control version keeps it allowed
(`hub.control_module_version`).

`async_unload_entry`:

1. `async_unload_platforms`; on success:
2. clears the compatibility and both maintenance **repair issues**
   (`async_clear_compatibility_issue` / `async_clear_maintenance_issues`),
3. stops the hub (`await basic_data.lawn_mower.async_stop()`),
4. removes the Assist intent **only when no other loaded entry remains**
   (`async_loaded_entries` minus this one). The actions stay registered.

`TerraMowBasicData` also owns the firmware-version compatibility logic
(`check_version_compatibility`, `get_compatibility_message`), producing a
`CompatibilityStatus` from the firmware's `overall` and `module.home_assistant`
versions against `const.MIN_REQUIRED_OVERALL_VERSION` / `MIN_SUPPORTED_HA_VERSION`
/ `CURRENT_HA_VERSION`.

## 4. The hub (`hub.TerraMowHub`)

The hub owns the MQTT connection and every piece of protocol state (dp caches,
robot mission/sub-mission/state enums, map/path/pose caches, HTTP fetch state).

- **`start()`** — calls `register_all_callbacks()`, installs the sync
  `_HubMqttClient` facade as `hub.mqtt_client`, and launches
  `_async_mqtt_runner()` as a **background task on the event loop**
  (`hass.async_create_background_task`).
- **`_async_mqtt_runner()`** — the connection task. Opens an
  `aiomqtt.Client` context (connect + clean disconnect on exit) and iterates
  `client.messages`, feeding each message to `on_mqtt_message`. On any
  exception (connect refused, connection lost, handler bug) it increments a
  failure counter, sets the connection-error flag (every entity, the lawn
  mower included, is unavailable while it is set), and sleeps with
  **exponential backoff** (`MQTT_RECONNECT_BASE_DELAY * 2^(n-1)`, capped at
  `MQTT_RECONNECT_MAX_DELAY`). Logging is **throttled**: first failure is
  `WARNING`, subsequent ones drop to `DEBUG`, so an unreachable/sleeping/
  docked mower doesn't flood the log.
- **`_async_on_connected`** — runs once per (re)connection: subscribes to
  `data_point/+/robot`, `data_point/+/app`, the `#` discovery wildcard
  (denial tolerated), the map info/meta topics, path/history meta, pose, and
  `model/name`; then actively requests compatibility info (publishes to
  dp 127) and the full weekly schedule (dp 122). Clears the error flag and
  notifies state listeners.
- **`_HubMqttClient`** — the sync facade command senders publish through. It
  keeps the tiny paho-like surface (`is_connected()`, `publish()` returning
  an object with `rc`) so `publish_data_point` stays synchronous and callable
  from the event loop *and* executor threads; the actual `aiomqtt` publish is
  handed to the loop (`async_create_task` / `run_coroutine_threadsafe`).
- **`async_stop()`** — sets `_stop_event`, cancels retry tasks and pending
  meta, then **cancels and awaits the connection task**, which unwinds the
  `async with` and sends the MQTT DISCONNECT — a reload/reconfigure never
  leaves a half-open connection or a still-reconnecting task behind.

Callback registries:

| Registry | Registrar | Fired from |
| --- | --- | --- |
| `callbacks: dict[int, list]` (per dp_id) | `register_callback(dp_id, cb)` | `on_mqtt_message` dp dispatch |
| `map_callbacks` | `register_map_callback` | `_update_map_info` / meta fetch |
| `pose_callbacks` | `register_pose_callback` | pose topic |
| `path_callbacks` / `history_path_callbacks` | `register_path_callback` / `register_history_path_callback` | meta-driven HTTP fetch |
| `_state_listeners` | `register_state_listener` | `_notify_state_listeners` (connection, dp_107, model) |

The map/pose/path/history registrars immediately replay the last cached value
to a newly-registered callback (via `hass.add_job`) so late-arriving entities
get current data.

**`on_mqtt_message`** dispatches by topic: `map/current/meta`,
`path/current/meta`, `path/history/meta` cache the raw meta then schedule the
async handler; `pose/current` caches and fans out to pose callbacks;
`map/current/info` and `model/name` are handled inline; anything matching
`data_point/{id}/robot` (regex `TOPIC_PATTERN`) is routed to the registered dp
callbacks.

## 5. Execution model (important)

MQTT runs natively on the Home Assistant event loop: the connection task,
`_async_on_connected`, `on_mqtt_message` and everything they call
synchronously (`_set_connection_error()`, `_handle_model_name()`,
`_notify_state_listeners()`) execute on the loop. Handlers are still
decoupled through `_dispatch`/`_dispatch_batch`
(`loop.call_soon_threadsafe`): dp callbacks and pose/map/path callbacks are
scheduled onto the loop as separate jobs, so every `on_*` handler
(`on_mission_status`, `on_battery_status`, …) and every push refresh runs as
its own loop callback and one handler's error never stops the next.
Device-registry updates are likewise scheduled via `_dispatch`.

One boundary still crosses threads: Home Assistant runs **sync entity
methods in executor threads** (the lawn mower's `start_mowing`/`pause`/
`dock`). Those paths go through the sync `publish_data_point` →
`_HubMqttClient.publish`, which detects it is off-loop and hands the publish
to the loop with `run_coroutine_threadsafe`; `get_cmd_seq()` stays
lock-protected for the same reason.

Consequence — the split responsibilities:

- **dp callbacks / `on_*` handlers run on the loop.** They may safely mutate
  caches and call loop-only APIs.
- **State listeners fire on the loop** (from `_set_connection_error`,
  `_handle_model_name` and `on_mission_status`), but the entity-side
  listeners keep their historical thread-safe idiom, which remains correct:
  - `lawn_mower.TerraMowLawnMowerEntity._on_hub_state` uses
    `safe_schedule_update_ha_state`.
  - `event.TerraMowMowerEventEntity._on_hub_state` computes the transition, then
    hands the actual `_trigger_event`/state-write to the loop via
    `hass.add_job(self._async_drain_pending)`.

`entity_utils` provides the guards:

- **`safe_write_ha_state` / `safe_schedule_update_ha_state`** — no-op (return
  early) when `entity.hass is None or entity.entity_id is None`, i.e. before
  `async_added_to_hass` completes or after removal, and swallow the
  `RuntimeError: Attribute hass is None` that MQTT-timing races otherwise raise
  (upstream issue #77). Everything that can write state off the happy path goes
  through these.
- **`PushUpdateMixin`** — declarative push updates. A subclass sets
  `_push_dp_ids: tuple[int, ...]` (and/or `_push_map_info = True`); in
  `async_added_to_hass` the mixin registers `_handle_push_update` for each dp id
  and `_handle_map_push_update` for the map topic. Both simply call
  `safe_write_ha_state(self)`, so the entity re-renders the moment the relevant
  MQTT data arrives instead of waiting for HA's 30 s poll. `for TYPE_CHECKING`
  the mixin declares an `Entity` base (dropped at runtime) so mypy resolves
  `super().async_added_to_hass()`.

## 6. Data-point catalog

Handlers registered in `register_all_callbacks()`. The device→HA payloads are
cached on the hub and exposed via `@property`; consuming entities read those
properties (mostly through `PushUpdateMixin._push_dp_ids`).

| dp_id | Dir | Hub handler | Cached property | Consumed by | Meaning |
| --- | --- | --- | --- | --- | --- |
| 8 | in | `on_battery_level` | `battery_level` | `BatterySensor` (push) | Battery percentage |
| 102 | in | `on_device_info` | `firmware_version_name`, `_robot_info` | firmware `UpdateEntity` (installed/latest version), device `sw_version` | Device/network info; carries the real app firmware version (`version`, e.g. "9.9.210") plus SN/MAC/IP (kept private) |
| 103 | **out** | — (`_start_normal_mow`, `start_select_region_clean`, `_start_edge_trim`, `_start_normal_recharge`) | — | lawn_mower, button, service | Start-mode command (global/select-region/edge-trim/return); edge-trim needs dp_127 `module.control` ≥ 8 |
| 105 | **out** | `_send_pause_command` | — | lawn_mower pause | Pause command |
| 106 | **out** | `_resume_mow` / `_resume_recharge` | — | lawn_mower resume | Resume command |
| 107 | in | `on_mission_status` | `task_status`, `mission`, `sub_mission`, `mission_state`, `power_mode`, `is_robot_navi_located`, `is_upgrading`, `has_error`, `back_to_station_reason`, `is_saving_data`, `is_data_conversion_in_progress` | lawn_mower, event, mission/sub-mission/state/active-job sensors (raw enum kept as their `protocol_value` attribute), power-mode, back-to-station, problem/rain/navigation/upgrading/saving/conversion binary sensors | Mission status (drives the whole activity model); fires state listeners |
| 108 | in | `on_battery_status` | `battery_status` | battery state/temperature sensors, charging + power-switch binary sensors, camera (battery-connected) | Battery status payload |
| 109 | in | `on_wifi_signal` | `wifi_signal` | **Wi-Fi signal** sensor | *Unofficial* — mower-side Wi-Fi signal % (~= 2·(dBm+100)); see [`data_point_unofficial.md`](./en/developers/data_point_unofficial.md) |
| 113 | in | `on_current_work_data` | `current_work_data` | current-session area/time/progress + job-type sensors | Current mowing-session work data |
| 115 | in | `on_active_error_code` | `active_error_code` | Fault sensor (via `active_error_codes` + `error_codes.describe_error`) | *Unofficial* — latest-error code, mirroring the newest dp_116 entry exactly as dp_114 mirrors the dp_123 event log; see [`data_point_unofficial.md`](./en/developers/data_point_unofficial.md) |
| 116 | in | `on_error_list` | `error_list` | Active-errors sensor, **Fault** sensor (readable text via `error_codes.py`), **Lift** / **Anti-theft boundary** alarms (via `fault_snapshot_codes`, unknown until the current connection's first list) | *Unofficial* — active-error list; see [`data_point_unofficial.md`](./en/developers/data_point_unofficial.md) |
| 117 | in | `on_map_status` | `map_status` | `map_status` sensor, map-detected/buildable/backing-up binary sensors | Map status flags |
| 118 | in | `on_map_save_progress` | `map_save_progress` | Map-save-progress sensor (diagnostic, disabled by default); also refreshes the sub-mission/state sensors so a completed save can decay their stale `SAVING_MAP`/`RUNNING` to idle (issue #142) | *Unofficial* — map-save/upload progress 0–100 %; see [`data_point_unofficial.md`](./en/developers/data_point_unofficial.md) |
| 119 | in | `on_command_ack` | `last_command_ack` | confirmed commands (`async_publish_with_ack`); rejection warnings | *Unofficial* — per-command ack channel (`seq` + `code`); the `start_select_region` service awaits it; see [`data_point_unofficial.md`](./en/developers/data_point_unofficial.md) |
| 120 | in / **out** | `on_map_edit_reply` (`MAP_EDIT_DP`) | `last_command_ack` | thorough-corner-cutting switch, high-grass edge-trim select | Map edits bound to the current map's `id`; replies `{seq, code}` (missing `code` = 0), only `code` 0 confirms, 203 = may already be applied; a setting absent from `mow_param` reads as off/disabled once dp_127 reports the map-level version (protobuf JSON omits defaults), otherwise unknown; see [`map_edit.md`](./en/developers/map_edit.md) |
| 122 | in / **out** | `on_full_schedule` | `full_schedule` | schedule calendar (full weekly view, editable via `async_add_schedule` / `async_modify_schedule` / `async_delete_schedule`); schedule master/weekday switches (`async_set_schedule_enabled` / `async_set_schedule_weekday_enabled`); `add_schedule`/`delete_schedule` services | Vendor-documented GET / switches / `add_param` / `modify_param` / `delete_param`; every write is confirmed by its dp_122 reply (seq + cmd_type) plus a verification `GET`; see [Schedule Control](./en/developers/data_point.md#schedule-control) |
| 123 | in | `on_event_data` | `event_list` | Last-event sensor | *Unofficial* — device event log; see [`data_point_unofficial.md`](./en/developers/data_point_unofficial.md) |
| 124 | in | `on_statistics_data` | `statistics_data` | total mowing time/jobs/area sensors | Lifetime statistics |
| 125 | in / **out** | `on_base_station_time` | `base_station_time` | remaining base-station-time sensor, reset button (writes `int_value:0`) | Base-station usage minutes; syncs maintenance repair issue |
| 126 | in / **out** | `on_blade_time` | `blade_time` | remaining blade-time sensor, reset button (writes `int_value:0`) | Blade-disk usage minutes; syncs maintenance repair issue |
| 127 | in / **out** | `on_compatibility_info` (`COMPATIBILITY_INFO_DP`) | `firmware_version_info`, `compatibility_status`/`_message` | version-compatibility sensor, firmware update entity (version *fallback* only) | Version/compatibility info (`overall.ha_module`, e.g. "28.3" — an internal compat number, **not** the app firmware version); requested on connect, drives compatibility repair issue + device `sw_version` fallback |
| 129 | in | `on_component_versions` | `component_versions` | firmware `UpdateEntity` attributes | Per-component firmware versions (`ap_app`, `main_controller`, `drive_wheel`, `mow_motor`, loaders) |
| 134 | in | `on_state_flag_134` | `state_flag_134` | "State flag 134" binary sensor (diagnostic, disabled by default) | *Unofficial* — undecoded binary flag (`enum_value` toggles 0/1); see [`data_point_unofficial.md`](./en/developers/data_point_unofficial.md) |
| 135 | in | `on_cellular_info` | `cellular_info` | cellular enabled/RSRP/RSRQ/type sensors | *Unofficial* — cellular/4G modem info; see [`data_point_unofficial.md`](./en/developers/data_point_unofficial.md) |
| 138 | in | `on_schedule_data` | `schedule_data` | next-scheduled-start sensor, schedule calendar | Upcoming scheduled mow slot |
| 150 | in | `on_advanced_settings` | `advanced_settings` | cliff/slope/after-rain-resume/force-single-base/force-cellular binary sensors, rain-threshold + resume-delay sensors | *Unofficial* — advanced settings (read-only); see [`data_point_unofficial.md`](./en/developers/data_point_unofficial.md) |
| 152 | in | `on_environment_info` | `environment_info` | sunrise/sunset sensors, defogger/illumination/daylight + manual-mapping binary sensors, map card ETA chip (today's sunset, via `build_status_payload`) | *Unofficial* — environment/status; see [`data_point_unofficial.md`](./en/developers/data_point_unofficial.md) |
| 154 | in | `on_operating_modes` | `operating_modes` | move/map/mow-mode sensors | *Unofficial* — operating modes; see [`data_point_unofficial.md`](./en/developers/data_point_unofficial.md) |
| 157 | in | `on_weather_info` | `weather_info` | extreme-weather binary sensor | *Unofficial* — extreme-weather warning; see [`data_point_unofficial.md`](./en/developers/data_point_unofficial.md) |
| 155 | in / **out** | `on_global_params` | `global_params` | mow-height/speed sensors, main-direction status, mow-speed/blade-speed/main-direction selects, all `number` entities | Global work parameters; writes go back to dp_155 (map-level `mow_param` settings are *not* written here — see dp_120) |

Notes:

- **Directions.** `in` = `data_point/{id}/robot` (device→HA); `out` =
  `data_point/{id}/app` published via `publish_data_point`. dp 103/105/106 are
  command-only. dp 155/125/126/127 are bidirectional.
- **dp_112 vs dp_127.** The compatibility handler is registered under
  `COMPATIBILITY_INFO_DP` (= **127**) and both the request and response use dp
  127. `on_compatibility_info`'s docstring says "(dp_112)", but that is a stale
  reference — there is **no** live handler bound to dp_112. Treat 127 as the
  compatibility/version data point.
- **Undocumented-dp discovery.** In `on_mqtt_message`, a
  `data_point/{id}/robot` message with no registered callback is logged once at
  `INFO` (with the first payload, truncated) and thereafter at `DEBUG`; the
  seen ids accumulate in `_seen_unknown_dp_ids` and appear in diagnostics under
  `unknown_data_points_seen`, while the latest raw payload per unhandled id is
  kept in `_unknown_dp_payloads` and exported under
  `unknown_data_point_payloads`. In addition, a bounded, timestamped **change
  history** per unhandled id (`_unknown_dp_history`, only value changes, capped
  at `UNKNOWN_DP_HISTORY_MAXLEN`) is exported under `unknown_data_point_history`
  so a single export shows how *dynamic* dps move over time. This is the
  intended way to discover new dps (lift-off alarms, error codes, schedule
  toggles, …) — export diagnostics and read the payloads/history to identify
  them.

## 7. Map / path pipeline

Live map/path/history are delivered as **metadata over MQTT** pointing at a
**gzipped JSON body fetched over HTTP** (HA compat v3+). The three flows are
symmetric — `_async_handle_map_meta`, `_async_handle_path_meta`,
`_async_handle_history_path_meta`:

1. `on_mqtt_message` caches the raw meta and schedules the async handler as
   its own loop job (via `_dispatch`).
2. **Seq guard.** Each meta carries a `seq`. A meta with `seq <= _{kind}_seq` is
   dropped. Path/history additionally detect a **backward seq** (new mowing
   session republishing from 0) and reset `_{kind}_seq`/`_{kind}_etag` so the
   fresh path isn't hidden until reload.
3. **No-seq throttle.** When `seq == -1` (unsequenced), fetches are rate-limited
   to one per `_no_seq_min_interval` (5 s) via `_{kind}_no_seq_last_fetch`.
4. **In-flight coalescing.** While a fetch is running (`_fetching_{kind}`) a
   newer meta is stored as `_pending_{kind}_meta` (kept only if it supersedes
   the pending one, per `_should_replace_pending`) and re-run in the `finally`.
5. **`_async_fetch_json`** builds `http://{host}:{http_port}{http_path}` with a
   `Bearer {token}` header and an **`If-None-Match: {etag}`** conditional. A
   `304` returns "not modified"; `>=400` fails; otherwise it captures the new
   `ETag`, manually gunzips bodies starting with the gzip magic
   (`\x1f\x8b`, decompressed in an executor), parses JSON, and caches it.
   Returns `(data, etag, ok, not_modified)`.
6. **Retry/backoff.** On failure `_schedule_{kind}_retry` runs
   `_async_retry_{kind}` after a growing delay (`_get_retry_delay`:
   2/5/10/30 s) using the last meta; a successful fetch resets the retry state.

Parsed map data is folded into `_map_info` by `_build_map_info_from_map_data`
(tolerant of `id`/`map_id`/`mapId` etc.; a changed map id resets the merge) and
fanned out to `map_callbacks`; path/history data fan out to their callbacks.

**Camera.** `TerraMowMapCamera` (`camera.py`) registers map, path, history,
pose and battery (dp_108) callbacks. Each callback stores the layer, invalidates
the cached PNG, rebuilds the static base image in an executor, and writes state.
`async_camera_image` renders the final scene (static map + paths + live robot
pose) off-thread. A `CoordinateTransformer` maps device coordinates into the
output canvas; output resolution comes from the `map_resolution` option. Two
entities are created: the normal camera and an opt-in borderless "clean-mode"
variant (`entity_registry_enabled_default = False`).

### 7.1 Cost control

Rendering a mow live is the integration's hottest path — a single mowing tick
touches map, path and pose — so several layers exist purely to keep a viewed
dashboard cheap. Change them only with the corresponding perf test in mind.

| Guard | Where | Effect |
| --- | --- | --- |
| `SCENE_PUSH_DEBOUNCE` (0.2 s) | `map_card.py` | Map/path/history pushes arriving in a burst collapse into one scene push |
| `_HUB_SCENE_CACHES` | `map_card.py` | One scene build is shared by every card/feed on the same hub instead of rebuilt per subscriber |
| Path-extraction cache | `map_card.py` | The live feed reuses the extracted path geometry across pushes rather than re-walking the protocol dicts |
| `COVERAGE_RECOMPUTE_INTERVAL` (12 s), `_HUB_COVERAGE_CACHES` | `map_card.py` | The per-zone mowed-% is O(edges × zones); it is recomputed at most this often while path and robot keep updating live |
| `STATIC_REBUILD_MIN_INTERVAL` (10 s) | `camera.py` | A streaming live view re-does the supersampled static base at most this often; an unviewed camera does no work at all (lazy render) |
| `COVERAGE_MAX_POINTS_PER_SEGMENT` (48) | `hub.py` | The persistent coverage store coarse-simplifies and caps each segment, so a long mow's cycle coverage stays small enough to keep across restarts |
| `MAX_SESSION_PATH_POINTS` (20 000), `MAX_COVERAGE_POINTS` (16 000) | `hub.py` | Total point budgets for the two archives. Over budget, the oldest segments are *re-simplified* with a coarsening tolerance (fewer vertices, same line — never index-thinned, which cuts corners into ghost diagonals) |
| `SESSION_PATH_MAX_SIMPLIFY_MM` (200), `COVERAGE_MAX_SIMPLIFY_MM` (300) | `hub.py` | Ceiling on that coarsening tolerance — the map's honesty guarantee. RDP holds every kept vertex within the tolerance of the original line, so a compacted track can never bridge a strip the mower did not mow. Once nothing can shrink inside the ceiling, the oldest tracks are dropped **whole**: an honest gap beats a straight line across unmowed lawn (issue #332) |

**Persistence.** Cycle-level mowed coverage and archived session mow paths are
stored so they survive a Home Assistant restart and a mid-session recharge
dock — the card and camera show the whole cycle, not just the current leg.
The mow path is split into **runs**, so a transit between two mowed strips does
not draw a phantom diagonal across the lawn.

**Cycle boundary.** What ends a cycle — and therefore clears the accumulated
coverage — is the **dp_113 session counters restarting at zero**, not
`MISSION_STATE_COMPLETE`. The firmware sends the completion flag when it docks
at dusk on an unfinished lawn and then resumes the same job the next morning,
and it sometimes omits it when a job really did end. Trusting the flag broke
both ways on the same lawn within ten days (issue #214): a resumed job lost
everything mowed the day before, and a genuinely new job was drawn on top of
the previous one's coverage. The counters have no such ambiguity — they hold
their final value after a job ends and restart only when the device begins a
new one. The flag is still recorded, but a resumed job (counters carrying
over) now keeps its coverage regardless of it.

## 8. Repair issues (`issues.py`)

Repair issues surface conditions that a bare sensor would bury, as actionable
dashboard cards.

- **Firmware compatibility** — `async_sync_compatibility_issue` mirrors
  `basic_data.compatibility_status` (computed in `on_compatibility_info` from
  dp_127). `UPGRADE_REQUIRED` → `firmware_ha_module_too_low` /
  `firmware_overall_too_low` (ERROR); `INCOMPATIBLE` → `firmware_incompatible`
  (ERROR); `DOWNGRADE_RECOMMENDED` → `plugin_downgrade_recommended` (WARNING);
  `COMPATIBLE` (including the version-limited case) **deletes** the issue. Issue
  id is per-entry (`firmware_incompatible_{entry_id}`).
- **Maintenance** — `async_sync_blade_maintenance_issue` (from dp_126) and
  `async_sync_base_station_maintenance_issue` (from dp_125) read the payload's
  `int_value` usage minutes and raise a WARNING issue once it reaches the cycle
  (`BLADE_MAINTENANCE_CYCLE_MINUTES` = 14400 min / 240 h;
  `BASE_STATION_MAINTENANCE_CYCLE_MINUTES` = 43200 min / 30 d), clearing it
  otherwise. Reset buttons write `int_value:0` back to dp_125/126; the mower's zero
  report both confirms the reset and clears the issue.

All three are cleared on unload by `async_clear_compatibility_issue` /
`async_clear_maintenance_issues`.

## 9. Config & discovery (`config_flow.py`)

- **User flow** (`async_step_user`) — asks for host + password, runs
  `validate_input`, sets the **host as the unique id** and aborts if already
  configured.
- **Zeroconf** (`async_step_zeroconf`) — triggered by `_mqtt._tcp.local.` with a
  `terramow*` name (`manifest.json`). Sets the unique id from the discovered
  host (updating `CONF_HOST` on an existing entry), then routes to
  `async_step_user_pass` which only asks for the password.
- **Reauth** (`async_step_reauth` → `_confirm`) — re-prompts for the password,
  re-validates, updates the entry and reloads. Entered when setup raised
  `ConfigEntryAuthFailed`.
- **Reconfigure** (`async_step_reconfigure`) — lets the user change host/password
  (e.g. after a DHCP IP change), aborting if the new host collides with another
  entry, then reloads.
- **Options** (`TerraMowOptionsFlow`) — three map-camera choices:
  `map_resolution` from `MAP_RESOLUTION_OPTIONS` (1024–4096, default 1024),
  `map_theme` (`light`/`dark`, default `light`) and `map_show_coverage`
  (boolean, default off). Changing any of them fires `_async_options_updated`,
  which reloads the entry.

`validate_input` proves connectivity by attempting an MQTT connect in an
executor: rc 4/5 → `InvalidAuth`, any other failure → `CannotConnect`.

## 10. Testing & quality gates

CI (`.github/workflows/validate.yml`) enforces:

- **100 % coverage on every supported Home Assistant version** — `pytest …
  --cov=custom_components/terramow --cov-fail-under=100`, with `branch = true`
  in `[tool.coverage.run]`, run as a matrix: the minimum HA release declared in
  `hacs.json` (HA 2025.3, Python 3.13) and the newest HA release (Python 3.14). The suite
  covers every line **and branch**; the floor cannot silently regress. A small
  `Tests` job reports the matrix result as the single required status.
- **`mypy` strict** — `mypy` with `[tool.mypy] strict = true`,
  `disallow_untyped_defs`, `warn_return_any`; `follow_imports = silent` so
  third-party gaps (homeassistant, …) don't break the gate. Every shipped
  module is fully typed.
- **hassfest** and **HACS** validation (the HACS job ignores store-only repo
  metadata: `topics description issues`).
- Blocking **ruff** lint and **`ruff format --check`** over
  `custom_components` and `tests` (ruff pinned in the workflow), `compileall`,
  and the map card ES-module check.
- All actions are pinned to commit SHAs; Dependabot keeps the pins current.

The **single `# pragma: no cover`** is in `hub.on_mqtt_message`: the
`int(match.group(1))` `ValueError` branch is unreachable because the topic regex
(`TOPIC_PATTERN`, `data_point/(\d+)/robot`) already guarantees the captured
group parses as an int — it exists only as defensive code, so it is excluded
from the coverage requirement. `[tool.coverage.report]` also excludes
`if TYPE_CHECKING:` blocks.
