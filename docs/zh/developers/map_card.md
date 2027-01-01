# 地图卡片数据流

集成通过 Home Assistant WebSocket API 提供实时地图数据流，供地图卡片使用，
其他前端也可以订阅。没有客户端订阅时不会构建任何数据；同一台割草机的所有
客户端共用一个数据流。

## 订阅

```json
{"id": 1, "type": "terramow/map/subscribe", "entity_id": "lawn_mower.terramow"}
```

用户需要该实体的读取权限。如果实体不是已加载的 TerraMow 割草机，返回
`not_found`。使用 `unsubscribe_events` 取消订阅。

## 事件

| `type` | 字段 | 含义 |
| --- | --- | --- |
| `scene` | `scene`、`path` | 完整地图，替换此前显示的全部内容。 |
| `path_append` | `points` | 把这些条目追加到路径末尾。 |
| `path` | `path` | 替换整条路径，例如开始新的作业时。 |
| `robot` | `robot` | 要显示的姿态；未知时为 `null`。 |
| `closed` | | 配置条目已卸载。实体恢复后请重新订阅。 |

订阅后，客户端先收到一个 `robot` 事件，并在地图可用后收到一个 `scene` 事件。
之后的事件只包含变化的部分。

## 数据

坐标为整数，使用地图自身的坐标系，与 `map/current` 一致。角度（`yaw`）单位为
弧度。

- `scene`：`map_id`、`name`、`resolution`、`extent`、`station`（`x`、`y`、
  `yaw`，或 `null`）、`regions`、`forbidden_zones` 和 `virtual_walls`。每个
  region 包含 `id`、`name`、`boundary` 和 `zones`；每个 zone 包含 `id`、
  `name`、`boundary`、`holes` 和 `center`。
- `path`：当前割草路径的 `[x, y]` 点列表。两点之间的 `null` 表示该段没有割草，
  不应连线。只包含当前地图上的割草路段。
- `robot`：`x`、`y`、`yaw` 和 `source`。`source` 为 `live_pose`；当割草机正在
  充电且没有有效姿态时为 `dock_fallback`。

## 卡片文件

集成在 `/terramow-frontend/terramow-map-card.js` 提供
`custom_components/terramow/frontend/terramow-map-card.js`，并将其注册为 Lovelace
资源。该文件直接使用，没有构建步骤，也没有 import 或 export。测试只需要 Node.js：

```bash
node --test tests/frontend/map_card.test.mjs
```
