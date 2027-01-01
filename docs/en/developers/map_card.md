# Map Card Feed

The integration offers a live map feed over the Home Assistant WebSocket API.
The map card uses it; other frontends can too. Nothing is built while no
client is subscribed, and all clients of a mower share one feed.

## Subscribing

```json
{"id": 1, "type": "terramow/map/subscribe", "entity_id": "lawn_mower.terramow"}
```

The user needs read permission for the entity. An entity that is not a loaded
TerraMow mower is answered with `not_found`. End the subscription with
`unsubscribe_events`.

## Events

| `type` | Fields | Meaning |
| --- | --- | --- |
| `scene` | `scene`, `path` | The full map. Replaces everything shown so far. |
| `path_append` | `points` | Add these entries to the end of the path. |
| `path` | `path` | Replace the path, for example when a new session starts. |
| `robot` | `robot` | The pose to show, or `null` if it is unknown. |
| `closed` | | The config entry was unloaded. Subscribe again when the entity is back. |

After subscribing, a client first gets a `robot` event and then, once the map is
known, a `scene` event. Later events carry only what changed.

## Data

Coordinates are whole numbers in the map's own coordinate system, the same one
`map/current` uses. Angles (`yaw`) are in radians.

- `scene`: `map_id`, `name`, `resolution`, `extent`, `station` (`x`, `y`,
  `yaw`, or `null`), `regions`, `forbidden_zones` and `virtual_walls`. Each
  region has an `id`, `name`, `boundary` and `zones`; each zone an `id`,
  `name`, `boundary`, `holes` and `center`.
- `path`: a flat list of `[x, y]` points of the current mowing path. `null`
  between two points means the mower did not mow there, so draw no line. Only
  mowed stretches of the current map are included.
- `robot`: `x`, `y`, `yaw` and `source`. The source is `live_pose`, or
  `dock_fallback` when the mower is charging and reports no valid pose.

## Card file

The integration serves `custom_components/terramow/frontend/terramow-map-card.js`
at `/terramow-frontend/terramow-map-card.js` and registers it as a Lovelace
resource. The file is used as it is: no build step, imports or exports. Its
tests need only Node.js:

```bash
node --test tests/frontend/map_card.test.mjs
```
