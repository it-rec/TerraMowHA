"""把 ha_map_v1 / ha_path_v1 / pose 整理成可绘制的场景。

纯函数，不依赖实体和图像库：PNG 地图相机与地图卡片共用同一份几何解析，
两者的画面因此保持一致。
"""

from __future__ import annotations

import math
from typing import Any


def _coerce_float(value: Any) -> float | None:
    """尽量把输入转换为浮点数。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _coerce_int(value: Any) -> int | None:
    """尽量把输入转换为整数。"""
    number = _coerce_float(value)
    if number is None:
        return None
    return int(number)


def _point_tuple(obj: Any) -> tuple[float, float] | None:
    """从对象提取 Point。"""
    if not isinstance(obj, dict):
        return None
    x = _coerce_float(obj.get("x"))
    y = _coerce_float(obj.get("y"))
    if x is None or y is None:
        return None
    return (x, y)


def _pose_tuple(obj: Any) -> dict[str, Any] | None:
    """从对象提取 Pose。"""
    point = _point_tuple(obj)
    if point is None:
        return None
    theta = _coerce_float(obj.get("theta"))
    yaw = _coerce_float(obj.get("yaw"))
    return {
        "x": point[0],
        "y": point[1],
        "theta": theta if theta is not None else yaw,
    }


def _polygon_points(polygon: dict[str, Any] | None) -> list[tuple[float, float]]:
    """从 Polygon 对象提取点列表。"""
    if not isinstance(polygon, dict):
        return []
    raw = polygon.get("points")
    if not isinstance(raw, list):
        return []
    points: list[tuple[float, float]] = []
    for item in raw:
        point = _point_tuple(item)
        if point is not None:
            points.append(point)
    return points


def _line_points(line: Any) -> list[tuple[float, float]]:
    """从 Line 或任意线性结构提取点列表。"""
    if isinstance(line, dict):
        direct = _polygon_points(line)
        if len(direct) >= 2:
            return direct
        candidates: list[tuple[float, float]] = []
        for key in (
            "start",
            "end",
            "start_point",
            "end_point",
            "point1",
            "point2",
            "from",
            "to",
        ):
            point = _point_tuple(line.get(key))
            if point is not None:
                candidates.append(point)
        if len(candidates) >= 2:
            return candidates
    return _collect_recursive_points(line, limit=8)


def _collect_recursive_points(data: Any, limit: int = 64) -> list[tuple[float, float]]:
    """递归收集任意对象中的点位。"""
    points: list[tuple[float, float]] = []
    stack = [data]
    while stack and len(points) < limit:
        item = stack.pop()
        point = _point_tuple(item)
        if point is not None:
            points.append(point)
        if isinstance(item, dict):
            for value in item.values():
                if isinstance(value, (dict, list, tuple)):
                    stack.append(value)
        elif isinstance(item, (list, tuple)):
            for value in item:
                if isinstance(value, (dict, list, tuple)):
                    stack.append(value)
    return _dedupe_points(points)


def _dedupe_points(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """按坐标去重。"""
    seen: set[tuple[int, int]] = set()
    result: list[tuple[float, float]] = []
    for point in points:
        key = (int(round(point[0] * 1000)), int(round(point[1] * 1000)))
        if key in seen:
            continue
        seen.add(key)
        result.append(point)
    return result


def _ellipse_points(ellipse: Any, segments: int = 36) -> list[tuple[float, float]]:
    """把 Ellipse 近似成多边形点集。"""
    if not isinstance(ellipse, dict):
        return []

    center = _point_tuple(ellipse.get("center"))
    if center is None:
        center = _point_tuple(ellipse)
    if center is None:
        points = _collect_recursive_points(ellipse, limit=8)
        center = points[0] if points else None
    if center is None:
        return []

    radius_x = _coerce_float(ellipse.get("radius_x"))
    radius_y = _coerce_float(ellipse.get("radius_y"))
    if radius_x is None:
        radius_x = _coerce_float(ellipse.get("rx"))
    if radius_y is None:
        radius_y = _coerce_float(ellipse.get("ry"))
    if radius_x is None:
        width = _coerce_float(ellipse.get("width"))
        if width is not None:
            radius_x = width / 2
    if radius_y is None:
        height = _coerce_float(ellipse.get("height"))
        if height is not None:
            radius_y = height / 2
    if radius_x is None:
        radius_x = _coerce_float(ellipse.get("major_radius"))
    if radius_y is None:
        radius_y = _coerce_float(ellipse.get("minor_radius"))
    if radius_x is None:
        radius_x = _coerce_float(ellipse.get("a"))
    if radius_y is None:
        radius_y = _coerce_float(ellipse.get("b"))
    if radius_x is None and radius_y is not None:
        radius_x = radius_y
    if radius_y is None and radius_x is not None:
        radius_y = radius_x
    if radius_x is None or radius_y is None or radius_x <= 0 or radius_y <= 0:
        return []

    rotation = _coerce_float(ellipse.get("rotation"))
    if rotation is None:
        rotation = _coerce_float(ellipse.get("angle"))
    if rotation is None:
        rotation = _coerce_float(ellipse.get("theta"))
        if rotation is not None and abs(rotation) > math.pi * 4:
            rotation = rotation / 1000.0
            rotation = math.degrees(rotation)
    rotation_rad = math.radians(rotation or 0.0)
    cos_a = math.cos(rotation_rad)
    sin_a = math.sin(rotation_rad)

    result: list[tuple[float, float]] = []
    cx, cy = center
    for index in range(segments):
        angle = 2 * math.pi * index / segments
        local_x = radius_x * math.cos(angle)
        local_y = radius_y * math.sin(angle)
        point_x = cx + local_x * cos_a - local_y * sin_a
        point_y = cy + local_x * sin_a + local_y * cos_a
        result.append((point_x, point_y))
    return result


def _extract_polygons(item: Any) -> list[list[tuple[float, float]]]:
    """从对象提取多边形列表。"""
    polygons: list[list[tuple[float, float]]] = []
    if not isinstance(item, dict):
        return polygons

    direct = _polygon_points(item)
    if len(direct) >= 3:
        polygons.append(direct)

    for key in ("boundary", "polygon"):
        points = _polygon_points(item.get(key))
        if len(points) >= 3:
            polygons.append(points)

    ellipse = item.get("ellipse")
    ellipse_points = _ellipse_points(ellipse)
    if len(ellipse_points) >= 3:
        polygons.append(ellipse_points)

    return polygons


def _extract_polylines(item: Any) -> list[list[tuple[float, float]]]:
    """从对象提取折线列表。"""
    polylines: list[list[tuple[float, float]]] = []
    if not isinstance(item, dict):
        return polylines
    for key in ("line", "polyline", "center_line"):
        points = _line_points(item.get(key))
        if len(points) >= 2:
            polylines.append(points)
    if not polylines:
        direct = _line_points(item)
        if len(direct) >= 2:
            polylines.append(direct)
    return polylines


def _feature_points(item: Any) -> list[tuple[float, float]]:
    """提取一个空间对象的所有点。"""
    points: list[tuple[float, float]] = []
    for polygon in _extract_polygons(item):
        points.extend(polygon)
    for polyline in _extract_polylines(item):
        points.extend(polyline)
    point = _point_tuple(item)
    if point is not None:
        points.append(point)
    pose = _pose_tuple(item)
    if pose is not None:
        points.append((pose["x"], pose["y"]))
    return _dedupe_points(points)


def _polygon_centroid(points: list[tuple[float, float]]) -> tuple[float, float] | None:
    """计算简单中心点。"""
    if not points:
        return None
    x = sum(point[0] for point in points) / len(points)
    y = sum(point[1] for point in points) / len(points)
    return (x, y)


def _extract_marker_points(items: list[Any]) -> list[tuple[float, float]]:
    """从一组对象提取中心点。"""
    markers: list[tuple[float, float]] = []
    for item in items:
        points = _feature_points(item)
        if points:
            marker = _polygon_centroid(points)
            if marker is not None:
                markers.append(marker)
    return _dedupe_points(markers)


def _extract_path_points(path_data: dict[str, Any]) -> list[dict[str, Any]]:
    """从 ha_path_v1 提取 PathPoint 列表。"""
    raw = path_data.get("points")
    if not isinstance(raw, list):
        return []
    result: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        position = _point_tuple(item.get("position"))
        if position is None:
            continue
        result.append(
            {
                "x": position[0],
                "y": position[1],
                "type": item.get("type", ""),
            }
        )
    return result


def _path_map_id(path_data: dict[str, Any]) -> int | None:
    """提取路径对应的地图 ID。"""
    if not isinstance(path_data, dict):
        return None
    return _coerce_int(path_data.get("map_id"))


def _path_point_key(point: dict[str, Any]) -> tuple[int, int, str]:
    """生成路径点去重键。"""
    return (
        int(round(point["x"] * 1000)),
        int(round(point["y"] * 1000)),
        str(point.get("type", "")),
    )


def _merge_path_points(
    history_points: list[dict[str, Any]],
    current_points: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """按“历史路径在前，当前路径在后”的方式拼接路径点。"""
    if not history_points:
        return list(current_points)
    if not current_points:
        return list(history_points)
    if _path_point_key(history_points[-1]) == _path_point_key(current_points[0]):
        return [*history_points, *current_points[1:]]
    return [*history_points, *current_points]


def _split_path_segments(
    path_points: list[dict[str, Any]],
) -> list[tuple[str, list[dict[str, Any]]]]:
    """按连续点类型拆分路径，并在可连续的类型边界保留一步衔接。"""
    segments: list[tuple[str, list[dict[str, Any]]]] = []
    segment: list[dict[str, Any]] = []
    segment_type = ""
    for point in path_points:
        point_type = str(point.get("type") or "")
        if segment and point_type != segment_type:
            previous = segment[-1]
            segments.append((segment_type, segment))
            # 恢复点两侧必须断开；其他类型切换由新段承接上一段的终点。
            segment = (
                [previous, point]
                if segment_type != "PATH_POINT_TYPE_RESUME"
                and point_type != "PATH_POINT_TYPE_RESUME"
                else [point]
            )
        else:
            segment.append(point)
        segment_type = point_type
    if segment:
        segments.append((segment_type, segment))
    return segments


def _extract_map_extent(map_data: dict[str, Any]) -> list[tuple[float, float]]:
    """根据 width/height/resolution/origin 推导地图外框。"""
    width = _coerce_float(map_data.get("width"))
    height = _coerce_float(map_data.get("height"))
    resolution = _coerce_float(map_data.get("resolution"))
    origin = _point_tuple(map_data.get("origin"))
    if width is None or height is None or resolution is None or origin is None:
        return []
    origin_x, origin_y = origin
    max_x = origin_x + width * resolution
    max_y = origin_y + height * resolution
    return [
        (origin_x, origin_y),
        (max_x, origin_y),
        (max_x, max_y),
        (origin_x, max_y),
    ]


def _coerce_angle_radians(value: Any, milli_radian: bool = False) -> float | None:
    """把角度转换成弧度。"""
    number = _coerce_float(value)
    if number is None:
        return None
    if milli_radian:
        return number / 1000.0
    return number


def _normalize_angle_radians(value: float) -> float:
    """把弧度归一化到 [-pi, pi)。"""
    return math.atan2(math.sin(value), math.cos(value))


def build_scene(
    map_data: dict[str, Any],
    path_data: dict[str, Any],
    history_path_data: dict[str, Any],
) -> dict[str, Any]:
    """把原始协议数据整理成可绘制的场景。"""
    map_data = map_data if isinstance(map_data, dict) else {}
    path_data = path_data if isinstance(path_data, dict) else {}
    history_path_data = history_path_data if isinstance(history_path_data, dict) else {}
    clean_info = map_data.get("clean_info", {})
    mow_param = map_data.get("mow_param", {})
    current_map_id = _coerce_int(map_data.get("id"))
    raw_current_path_points = _extract_path_points(path_data)
    raw_history_path_points = _extract_path_points(history_path_data)
    current_path_points = raw_current_path_points
    history_path_points = raw_history_path_points
    current_path_map_id = _path_map_id(path_data)
    history_path_map_id = _path_map_id(history_path_data)
    target_map_id = current_map_id
    if target_map_id is None:
        # 没有地图 ID 时，转移点不能优先于另一份路径中的可绘制割草点。
        if current_path_map_id is not None and any(
            point["type"] == "PATH_POINT_TYPE_CLEANING" for point in current_path_points
        ):
            target_map_id = current_path_map_id
        elif history_path_map_id is not None and any(
            point["type"] == "PATH_POINT_TYPE_CLEANING" for point in history_path_points
        ):
            target_map_id = history_path_map_id

    path_map_mismatch = False
    if (
        target_map_id is not None
        and current_path_map_id is not None
        and current_path_map_id != target_map_id
    ):
        current_path_points = []
        path_map_mismatch = True
    if (
        target_map_id is not None
        and history_path_map_id is not None
        and history_path_map_id != target_map_id
    ):
        history_path_points = []
        path_map_mismatch = True

    combined_path_points = _merge_path_points(history_path_points, current_path_points)
    display_path_data = (
        path_data
        if current_path_points
        else history_path_data
        if history_path_points
        else path_data
    )
    selected_ids: set[int] = set()
    if isinstance(clean_info, dict):
        select_region = clean_info.get("select_region", {})
        if isinstance(select_region, dict):
            for region_id in select_region.get("region_id", []):
                integer = _coerce_int(region_id)
                if integer is not None:
                    selected_ids.add(integer)

    region_param_ids: set[int] = set()
    if isinstance(mow_param, dict):
        for item in mow_param.get("regions", []):
            if not isinstance(item, dict):
                continue
            region_id = _coerce_int(item.get("id"))
            if region_id is not None:
                region_param_ids.add(region_id)

    scene: dict[str, Any] = {
        "rotation_deg": _coerce_float(map_data.get("map_view_rotate_angle")) or 0.0,
        "map_extent": _extract_map_extent(map_data),
        "origin": _point_tuple(map_data.get("origin")),
        "station_pose": _pose_tuple(map_data.get("station_pose")),
        "path_points": combined_path_points,
        "current_path_points": current_path_points,
        "history_path_points": history_path_points,
        # 分段仍需非割草点；诊断计数继续表示最终未绘制的原始点数。
        "filtered_non_cleaning_point_count": {
            "current": len(raw_current_path_points)
            - sum(
                point["type"] == "PATH_POINT_TYPE_CLEANING"
                for point in current_path_points
            ),
            "history": len(raw_history_path_points)
            - sum(
                point["type"] == "PATH_POINT_TYPE_CLEANING"
                for point in history_path_points
            ),
        },
        "path_display_id": display_path_data.get("id"),
        "path_display_type": display_path_data.get("type"),
        "path_map_mismatch": path_map_mismatch,
        "regions": [],
        "forbidden_zones": [],
        "physical_forbidden_zones": [],
        "pass_through_zones": [],
        "required_zones": [],
        "obstacles": [],
        "virtual_walls": [],
        "cross_boundary_tunnels": [],
        "virtual_cross_boundary_tunnels": [],
        "cross_boundary_markers": _extract_marker_points(
            map_data.get("cross_boundary_markers", [])
        ),
        "trapped_points": _extract_marker_points(map_data.get("trapped_points", [])),
        "maintenance_points": _extract_marker_points(
            map_data.get("maintenance_points", [])
        ),
        "draw_region_polygons": [],
        "move_target_point": None,
    }

    all_points: list[tuple[float, float]] = []
    all_points.extend(scene["map_extent"])

    if scene["origin"] is not None:
        all_points.append(scene["origin"])
    if scene["station_pose"] is not None:
        all_points.append((scene["station_pose"]["x"], scene["station_pose"]["y"]))

    for region in map_data.get("regions", []):
        if not isinstance(region, dict):
            continue
        region_boundary = _polygon_points(region.get("boundary"))
        region_record: dict[str, Any] = {
            "id": _coerce_int(region.get("id")),
            "name": region.get("name"),
            "boundary": region_boundary,
            "sub_regions": [],
            "edge_lines": [],
        }
        all_points.extend(region_boundary)

        for edge_segment in region.get("edge_segments", []):
            edge_line = _line_points(edge_segment)
            if len(edge_line) >= 2:
                region_record["edge_lines"].append(edge_line)
                all_points.extend(edge_line)

        for obstacle in region.get("obstacles", []):
            obstacle_polygons = _extract_polygons(obstacle)
            for polygon in obstacle_polygons:
                scene["obstacles"].append(polygon)
                all_points.extend(polygon)

        for sub_region in region.get("sub_regions", []):
            if not isinstance(sub_region, dict):
                continue
            sub_boundary = _polygon_points(sub_region.get("boundary"))
            inner_boundaries: list[list[tuple[float, float]]] = []
            for inner in sub_region.get("inner_boundarys", []):
                points = _polygon_points(inner)
                if len(points) >= 3:
                    inner_boundaries.append(points)
                    all_points.extend(points)

            edge_lines: list[list[tuple[float, float]]] = []
            for key in ("edge_segments", "boudary_polyline_descriptions"):
                for edge_segment in sub_region.get(key, []):
                    points = _line_points(edge_segment)
                    if len(points) >= 2:
                        edge_lines.append(points)
                        all_points.extend(points)

            center = _point_tuple(sub_region.get("center"))
            if center is None and sub_boundary:
                center = _polygon_centroid(sub_boundary)
            sub_id = _coerce_int(sub_region.get("id"))
            selected = bool(sub_region.get("is_selected_for_mow")) or (
                sub_id in selected_ids if sub_id is not None else False
            )
            region_record["sub_regions"].append(
                {
                    "id": sub_id,
                    "name": sub_region.get("name"),
                    "boundary": sub_boundary,
                    "center": center,
                    "selected": selected,
                    "order": _coerce_int(sub_region.get("selected_for_mow_order")),
                    "has_custom_param": sub_id in region_param_ids
                    if sub_id is not None
                    else False,
                    "inner_boundaries": inner_boundaries,
                    "edge_lines": edge_lines,
                }
            )
            all_points.extend(sub_boundary)
            if center is not None:
                all_points.append(center)

        scene["regions"].append(region_record)

    for key in (
        "forbidden_zones",
        "physical_forbidden_zones",
        "pass_through_zones",
        "required_zones",
    ):
        for item in map_data.get(key, []):
            for polygon in _extract_polygons(item):
                scene[key].append(polygon)
                all_points.extend(polygon)

    for obstacle in map_data.get("obstacles", []):
        for polygon in _extract_polygons(obstacle):
            scene["obstacles"].append(polygon)
            all_points.extend(polygon)

    for wall in map_data.get("virtual_walls", []):
        for line in _extract_polylines(wall):
            scene["virtual_walls"].append(line)
            all_points.extend(line)

    for key in ("cross_boundary_tunnels", "virtual_cross_boundary_tunnels"):
        for item in map_data.get(key, []):
            polygons = _extract_polygons(item)
            polylines = _extract_polylines(item)
            scene[key].append({"polygons": polygons, "polylines": polylines})
            for polygon in polygons:
                all_points.extend(polygon)
            for polyline in polylines:
                all_points.extend(polyline)

    if isinstance(clean_info, dict):
        draw_region = clean_info.get("draw_region", {})
        if isinstance(draw_region, dict):
            for polygon in draw_region.get("regions", []):
                points = _polygon_points(polygon)
                if len(points) >= 3:
                    scene["draw_region_polygons"].append(points)
                    all_points.extend(points)
        move_to_target = clean_info.get("move_to_target_point", {})
        if isinstance(move_to_target, dict):
            scene["move_target_point"] = _point_tuple(
                move_to_target.get("target_point")
            )
            if scene["move_target_point"] is not None:
                all_points.append(scene["move_target_point"])

    # 隐藏路径点只用于拆分作业段，不能把画面缩放到未绘制的转移路线。
    for path_point in scene["path_points"]:
        if path_point["type"] == "PATH_POINT_TYPE_CLEANING":
            all_points.append((path_point["x"], path_point["y"]))

    scene["all_points"] = _dedupe_points(all_points)
    scene["scene_counts"] = {
        "regions": len(scene["regions"]),
        "sub_regions": sum(len(region["sub_regions"]) for region in scene["regions"]),
        "forbidden_zones": len(scene["forbidden_zones"]),
        "physical_forbidden_zones": len(scene["physical_forbidden_zones"]),
        "pass_through_zones": len(scene["pass_through_zones"]),
        "required_zones": len(scene["required_zones"]),
        "obstacles": len(scene["obstacles"]),
        "virtual_walls": len(scene["virtual_walls"]),
        "cross_boundary_tunnels": len(scene["cross_boundary_tunnels"]),
        "virtual_cross_boundary_tunnels": len(scene["virtual_cross_boundary_tunnels"]),
        "cross_boundary_markers": len(scene["cross_boundary_markers"]),
        "trapped_points": len(scene["trapped_points"]),
        "maintenance_points": len(scene["maintenance_points"]),
        "path_points": len(scene["path_points"]),
        "current_path_points": len(scene["current_path_points"]),
        "history_path_points": len(scene["history_path_points"]),
        "filtered_non_cleaning_path_points": (
            scene["filtered_non_cleaning_point_count"]["current"]
            + scene["filtered_non_cleaning_point_count"]["history"]
        ),
    }
    scene["rendered_layers"] = [
        "map_extent",
        "regions",
        "sub_regions",
        "pass_through_zones",
        "required_zones",
        "forbidden_zones",
        "physical_forbidden_zones",
        "obstacles",
        "virtual_walls",
        "cross_boundary_tunnels",
        "virtual_cross_boundary_tunnels",
        "cross_boundary_markers",
        "trapped_points",
        "maintenance_points",
        "path",
        "station_pose",
        "move_target",
        "summary_hud",
    ]
    return scene


def _live_robot_pose(pose: dict[str, Any]) -> dict[str, Any] | None:
    """解析实时 pose，并标记是否为全 0 无效姿态。"""
    if not isinstance(pose, dict) or not pose:
        return None
    x = _coerce_float(pose.get("x"))
    y = _coerce_float(pose.get("y"))
    raw_yaw = _coerce_float(pose.get("yaw"))
    if x is None or y is None:
        return None
    return {
        "x": x,
        "y": y,
        "yaw": raw_yaw,
        "is_zero": raw_yaw is not None and x == 0.0 and y == 0.0 and raw_yaw == 0.0,
    }


def display_robot_state(
    pose: dict[str, Any],
    map_data: dict[str, Any],
    battery_connected: bool | None,
) -> dict[str, Any]:
    """决定地图上最终显示的机器人姿态。"""
    live_pose = _live_robot_pose(pose)
    if live_pose is not None and not live_pose["is_zero"]:
        return {
            "source": "live_pose",
            "live_pose_valid": True,
            "battery_connected": battery_connected,
            "display_pose": {
                "x": live_pose["x"],
                "y": live_pose["y"],
                "yaw": _coerce_angle_radians(live_pose["yaw"]),
            },
        }

    station_pose = _pose_tuple(map_data.get("station_pose"))
    if (
        live_pose is not None
        and live_pose["is_zero"]
        and battery_connected is True
        and station_pose is not None
    ):
        station_theta = _coerce_angle_radians(
            station_pose.get("theta"), milli_radian=True
        )
        robot_yaw = None
        if station_theta is not None:
            robot_yaw = _normalize_angle_radians(station_theta + math.pi)
        return {
            "source": "dock_fallback",
            "live_pose_valid": False,
            "battery_connected": battery_connected,
            "display_pose": {
                "x": station_pose["x"],
                "y": station_pose["y"],
                "yaw": robot_yaw,
            },
        }

    return {
        "source": "unavailable",
        "live_pose_valid": False,
        "battery_connected": battery_connected,
        "display_pose": None,
    }


def charger_connected(battery_status: Any) -> bool | None:
    """从 dp_108 电池状态读取是否已连接充电器；未知时返回 None。"""
    if not isinstance(battery_status, dict):
        return None
    connected = battery_status.get("charger_connected")
    return None if connected is None else bool(connected)
