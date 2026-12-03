#!/usr/bin/env python3
"""从本地 OSM WGS84 数据确定性生成跑道轨迹与预览；不连接任何设备。"""

from __future__ import annotations

import argparse
import bisect
import csv
import hashlib
import io
import json
import math
import sys
from collections import deque
from pathlib import Path


BASE = Path(__file__).resolve().parent
DEFAULT_SOURCE = BASE / "setup-cache" / "campus-osm-data.json"
CAMPUS_WAY_ID = 949987852
TRACK_WAY_ID = 1412416866
REFERENCE_URL = "https://surl.amap.com/1JFy0dMS1B5Ok"
EARTH_RADIUS_M = 6371008.8
REQUESTED_DISTANCE_M = 6000.0
TOTAL_DISTANCE_M = 6020.0
PACE_SECONDS_PER_KM = 320.0
DURATION_SECONDS = 1926.4
SAMPLE_INTERVAL_SECONDS = 1.0


def haversine(a, b):
    """输入 (纬度, 经度)，返回平均地球半径下的大圆距离（米）。"""
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    h = math.sin((lat2 - lat1) / 2) ** 2
    h += math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1.0, max(0.0, h))))


def great_circle_point(a, b, fraction):
    if fraction <= 0:
        return a
    if fraction >= 1:
        return b
    angle = haversine(a, b) / EARTH_RADIUS_M
    if angle == 0:
        return a
    if math.isclose(math.sin(angle), 0.0, abs_tol=1e-14):
        raise ValueError("源折线含对跖点，无法唯一插值。")
    weight_a = math.sin((1 - fraction) * angle) / math.sin(angle)
    weight_b = math.sin(fraction * angle) / math.sin(angle)
    lat_a, lon_a = map(math.radians, a)
    lat_b, lon_b = map(math.radians, b)
    x = weight_a * math.cos(lat_a) * math.cos(lon_a) + weight_b * math.cos(lat_b) * math.cos(lon_b)
    y = weight_a * math.cos(lat_a) * math.sin(lon_a) + weight_b * math.cos(lat_b) * math.sin(lon_b)
    z = weight_a * math.sin(lat_a) + weight_b * math.sin(lat_b)
    return math.degrees(math.atan2(z, math.hypot(x, y))), math.degrees(math.atan2(y, x))


def extract_unique_cycle(refs):
    """删除无向图支线，要求剩余部分是一个且仅一个简单闭环。"""
    adjacency = {}
    for left, right in zip(refs, refs[1:]):
        if left == right:
            raise ValueError("跑道源数据含零长度重复节点，无法确定闭环。")
        adjacency.setdefault(left, set()).add(right)
        adjacency.setdefault(right, set()).add(left)
    original_ids = set(adjacency)
    leaves = deque(node for node, neighbors in adjacency.items() if len(neighbors) < 2)
    while leaves:
        node = leaves.popleft()
        if node not in adjacency:
            continue
        for neighbor in tuple(adjacency[node]):
            adjacency[neighbor].discard(node)
            if len(adjacency[neighbor]) < 2:
                leaves.append(neighbor)
        del adjacency[node]
    if len(adjacency) < 3 or any(len(neighbors) != 2 for neighbors in adjacency.values()):
        raise ValueError("跑道剪去支线后不是唯一简单闭环；未生成轨迹文件。")
    start_index = next(index for index, node in enumerate(refs) if node in adjacency)
    start = refs[start_index]
    first_neighbor = refs[start_index + 1] if start_index + 1 < len(refs) else None
    if first_neighbor not in adjacency[start]:
        raise ValueError("无法按原始 OSM 顺序确定跑道方向。")
    cycle = [start]
    previous, current = start, first_neighbor
    while current != start:
        if current in cycle or len(cycle) > len(adjacency):
            raise ValueError("跑道闭环存在重复内部节点。")
        cycle.append(current)
        choices = adjacency[current] - {previous}
        if len(choices) != 1:
            raise ValueError("跑道方向不唯一。")
        previous, current = current, next(iter(choices))
    if set(cycle) != set(adjacency):
        raise ValueError("源跑道包含多个闭环，无法唯一匹配。")
    return cycle + [start], sorted(original_ids - set(cycle))


def make_projector(coordinates):
    origin_lat = sum(point[0] for point in coordinates) / len(coordinates)
    origin_lon = sum(point[1] for point in coordinates) / len(coordinates)
    cos_lat = math.cos(math.radians(origin_lat))
    def project(point):
        return (
            EARTH_RADIUS_M * math.radians(point[1] - origin_lon) * cos_lat,
            EARTH_RADIUS_M * math.radians(point[0] - origin_lat),
        )
    return project


def cross(a, b, c):
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def on_segment(p, a, b):
    return abs(cross(a, b, p)) < 1e-7 and (
        min(a[0], b[0]) - 1e-8 <= p[0] <= max(a[0], b[0]) + 1e-8
        and min(a[1], b[1]) - 1e-8 <= p[1] <= max(a[1], b[1]) + 1e-8
    )


def segments_intersect(a, b, c, d):
    sides = cross(a, b, c), cross(a, b, d), cross(c, d, a), cross(c, d, b)
    if sides[0] * sides[1] < 0 and sides[2] * sides[3] < 0:
        return True
    return on_segment(c, a, b) or on_segment(d, a, b) or on_segment(a, c, d) or on_segment(b, c, d)


def validate_simple_ring(ring, label):
    if len(ring) < 4 or ring[0] != ring[-1] or len(set(ring[:-1])) != len(ring) - 1:
        raise ValueError(f"{label}不是有效简单闭环。")
    count = len(ring) - 1
    for i in range(count):
        for j in range(i + 1, count):
            if j == i + 1 or (i == 0 and j == count - 1):
                continue
            if segments_intersect(ring[i], ring[i + 1], ring[j], ring[j + 1]):
                raise ValueError(f"{label}有自交，无法确认路线。")


def inside_polygon(point, polygon):
    inside = False
    for a, b in zip(polygon, polygon[1:]):
        if on_segment(point, a, b):
            return True
        if (a[1] > point[1]) != (b[1] > point[1]):
            crossing_x = (b[0] - a[0]) * (point[1] - a[1]) / (b[1] - a[1]) + a[0]
            if point[0] < crossing_x:
                inside = not inside
    return inside


def point_segment_distance(point, a, b):
    squared_length = (b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2
    if squared_length == 0:
        return math.dist(point, a)
    fraction = ((point[0] - a[0]) * (b[0] - a[0]) + (point[1] - a[1]) * (b[1] - a[1])) / squared_length
    fraction = min(1.0, max(0.0, fraction))
    return math.dist(point, (a[0] + fraction * (b[0] - a[0]), a[1] + fraction * (b[1] - a[1])))


def route_point(ring, cumulative, distance):
    location = distance % cumulative[-1]
    index = min(bisect.bisect_right(cumulative, location) - 1, len(ring) - 2)
    fraction = (location - cumulative[index]) / (cumulative[index + 1] - cumulative[index])
    return great_circle_point(ring[index], ring[index + 1], fraction)


def csv_text(samples):
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["elapsed_seconds", "latitude", "longitude", "altitude_m"])
    for elapsed, latitude, longitude in samples:
        writer.writerow([f"{elapsed:.6f}".rstrip("0").rstrip("."), f"{latitude:.10f}", f"{longitude:.10f}", "0"])
    return buffer.getvalue()


def preview_svg(campus, ring, start, end, project, metadata):
    """矢量预览只使用源边界及源跑道，图示坐标为局部等距近似投影。"""
    width, height = 1280, 900
    campus_xy = [project(point) for point in campus]
    track_xy = [project(point) for point in ring]
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">']
    out.append('<rect width="1280" height="900" fill="#f5f7f8"/>')
    out.append('<style>text{font-family:"Microsoft YaHei UI","Microsoft YaHei","Noto Sans CJK SC",sans-serif;fill:#17252f}.muted{fill:#536775}.label{font-size:15px}</style>')
    out.append('<text x="42" y="50" font-size="27" font-weight="700">华南师范大学（汕尾校区）｜跑道路线预览</text>')
    out.append('<text x="42" y="80" font-size="16" class="muted">WGS84 · 目标 6000 米 / 生成 6020 米 · 配速 5:20 / 公里 · 1926.4 秒 · 每 1 秒采样</text>')
    out.append('<rect x="30" y="105" width="720" height="660" rx="16" fill="white" stroke="#dbe3e7"/>')
    out.append('<rect x="770" y="105" width="480" height="510" rx="16" fill="white" stroke="#dbe3e7"/>')
    out.append('<text x="55" y="141" font-size="18" font-weight="700">校区边界与跑道位置</text>')
    out.append('<text x="795" y="141" font-size="18" font-weight="700">跑道放大：按原始节点方向绕圈</text>')
    def draw_map(points, box, include_campus, scale_bar_m):
        left, top, box_width, box_height = box
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        scale = min(box_width / (max(xs) - min(xs)), box_height / (max(ys) - min(ys)))
        mid_x, mid_y = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
        def screen(point):
            x, y = project(point)
            return left + box_width / 2 + (x - mid_x) * scale, top + box_height / 2 - (y - mid_y) * scale
        def path(coordinates):
            return " ".join(("M" if index == 0 else "L") + f"{screen(point)[0]:.2f},{screen(point)[1]:.2f}" for index, point in enumerate(coordinates)) + " Z"
        if include_campus:
            out.append(f'<path d="{path(campus)}" fill="#e9f3e9" stroke="#5c8060" stroke-width="2"/>')
        out.append(f'<path d="{path(ring)}" fill="#fff1ef" stroke="#d65042" stroke-width="{3 if include_campus else 4}" stroke-linejoin="round"/>')
        for point, color, label, offset_y in ((start, "#167a5a", "起点", -12), (end, "#9e3574", "终点", 23)):
            sx, sy = screen(point)
            out.append(f'<circle cx="{sx:.2f}" cy="{sy:.2f}" r="5" fill="{color}" stroke="white" stroke-width="2"/>')
            if not include_campus:
                out.append(f'<text x="{sx + 10:.2f}" y="{sy + offset_y:.2f}" font-size="14" fill="{color}">{label}</text>')
        arrow_x, arrow_y = left + box_width - 15, top + 28
        out.append(f'<path d="M{arrow_x},{arrow_y + 18} L{arrow_x},{arrow_y - 10} M{arrow_x - 5},{arrow_y - 2} L{arrow_x},{arrow_y - 10} L{arrow_x + 5},{arrow_y - 2}" stroke="#536775" fill="none" stroke-width="2"/>')
        out.append(f'<text x="{arrow_x - 6}" y="{arrow_y - 18}" font-size="13">N</text>')
        bar_x, bar_y = left + 4, top + box_height + 23
        out.append(f'<path d="M{bar_x},{bar_y - 5} V{bar_y} H{bar_x + scale_bar_m * scale:.2f} V{bar_y - 5}" stroke="#536775" fill="none" stroke-width="2"/>')
        out.append(f'<text x="{bar_x}" y="{bar_y + 20}" font-size="13" class="muted">{scale_bar_m} 米</text>')
    draw_map(campus_xy, (60, 170, 660, 515), True, 100)
    draw_map(track_xy, (805, 175, 405, 355), False, 50)
    loop_m = metadata["loop"]["length_m"]
    full_laps = metadata["route"]["complete_laps"]
    remainder = metadata["route"]["final_partial_lap_m"]
    out.append('<rect x="770" y="633" width="480" height="132" rx="16" fill="#edf2f5"/>')
    out.append(f'<text x="795" y="665" font-size="16">OSM 闭环长度：{loop_m:.2f} 米（非实测认证圈长）</text>')
    out.append(f'<text x="795" y="696" font-size="16">路线组成：{full_laps} 圈 + {remainder:.2f} 米</text>')
    out.append('<text x="795" y="727" font-size="15" class="muted">首段支线已排除；起点与终点均位于源跑道上。</text>')
    out.append('<text x="42" y="803" font-size="16" font-weight="700">数据说明：OpenStreetMap 社区地图；未现场测绘，不代表校方正式路线。</text>')
    out.append('<text x="42" y="832" font-size="14" class="muted">本图只展示地图路线与采样方案；坐标、校区边界和圈长取决于源地图精度。</text>')
    out.append('<a href="https://www.openstreetmap.org/copyright"><text x="42" y="861" font-size="14" fill="#246c91">© OpenStreetMap contributors · ODbL</text></a>')
    out.append(f'<a href="https://www.openstreetmap.org/way/{TRACK_WAY_ID}"><text x="625" y="861" font-size="14" fill="#246c91">跑道 way/{TRACK_WAY_ID}</text></a>')
    out.append(f'<a href="https://www.openstreetmap.org/way/{CAMPUS_WAY_ID}"><text x="930" y="861" font-size="14" fill="#246c91">校区 way/{CAMPUS_WAY_ID}</text></a>')
    out.append('</svg>')
    return "\n".join(out) + "\n"


def build(source_path):
    raw_source = Path(source_path).read_bytes()
    source = json.loads(raw_source.decode("utf-8-sig"))
    if source.get("coordinate_system") != "WGS84":
        raise ValueError("源数据未明确采用 WGS84，未生成轨迹。")
    elements = source.get("elements", [])
    ways = {element["id"]: element for element in elements if element.get("type") == "way"}
    raw_nodes = {element["id"]: element for element in elements if element.get("type") == "node"}
    if CAMPUS_WAY_ID not in ways or TRACK_WAY_ID not in ways:
        raise ValueError("源数据缺少指定校区或跑道 way。")
    campus_way, track_way = ways[CAMPUS_WAY_ID], ways[TRACK_WAY_ID]
    if campus_way.get("tags", {}).get("amenity") != "university":
        raise ValueError("指定校区 way 没有大学标记。")
    if track_way.get("tags", {}).get("leisure") != "track" or track_way.get("tags", {}).get("sport") != "running":
        raise ValueError("指定跑道 way 缺少田径跑道标记。")
    required_ids = set(campus_way["nodes"]) | set(track_way["nodes"])
    if not required_ids.issubset(raw_nodes):
        raise ValueError("源数据缺少闭环或边界节点坐标。")
    coordinates = {}
    for node_id in required_ids:
        point = float(raw_nodes[node_id]["lat"]), float(raw_nodes[node_id]["lon"])
        if not all(map(math.isfinite, point)) or not -90 <= point[0] <= 90 or not -180 <= point[1] <= 180:
            raise ValueError(f"节点 {node_id} 的 WGS84 坐标无效。")
        coordinates[node_id] = point
    cycle_ids, excluded_ids = extract_unique_cycle(track_way["nodes"])
    campus_ids = campus_way["nodes"]
    campus = [coordinates[node_id] for node_id in campus_ids]
    ring = [coordinates[node_id] for node_id in cycle_ids]
    project = make_projector(campus[:-1])
    campus_xy, ring_xy = [project(point) for point in campus], [project(point) for point in ring]
    validate_simple_ring(campus_xy, "大学边界")
    validate_simple_ring(ring_xy, "跑道")
    if not all(inside_polygon(point, campus_xy) for point in ring_xy):
        raise ValueError("跑道有节点位于大学边界外，未生成轨迹。")
    if any(segments_intersect(a, b, c, d) for a, b in zip(ring_xy, ring_xy[1:]) for c, d in zip(campus_xy, campus_xy[1:])):
        raise ValueError("跑道边与大学边界相交，未生成轨迹。")
    cumulative = [0.0]
    for a, b in zip(ring, ring[1:]):
        length = haversine(a, b)
        if length <= 0:
            raise ValueError("跑道闭环含零长度边。")
        cumulative.append(cumulative[-1] + length)
    loop_length = cumulative[-1]
    dense_ring = [route_point(ring, cumulative, loop_length * index / math.ceil(loop_length)) for index in range(math.ceil(loop_length))]
    if not all(inside_polygon(project(point), campus_xy) for point in dense_ring):
        raise ValueError("大圆插值后的跑道有位置越出校区边界。")
    times = [float(index) for index in range(math.floor(DURATION_SECONDS) + 1)]
    if times[-1] < DURATION_SECONDS:
        times.append(DURATION_SECONDS)
    samples = [(elapsed, *route_point(ring, cumulative, TOTAL_DISTANCE_M * elapsed / DURATION_SECONDS)) for elapsed in times]
    csv_content = csv_text(samples)
    # 检查最终写出的十进制数，避免把未舍入的内存数误当成文件精度。
    written_samples = [(float(row["elapsed_seconds"]), float(row["latitude"]), float(row["longitude"])) for row in csv.DictReader(io.StringIO(csv_content))]
    segment_lengths = [haversine(a[1:], b[1:]) for a, b in zip(written_samples, written_samples[1:])]
    sampled_length = math.fsum(segment_lengths)
    shortfall = TOTAL_DISTANCE_M - sampled_length
    sampling_error_limit = TOTAL_DISTANCE_M - REQUESTED_DISTANCE_M
    if abs(shortfall) > sampling_error_limit or sampled_length < REQUESTED_DISTANCE_M:
        raise ValueError(f"1 秒采样的距离误差异常：{shortfall:.6f} 米；未生成轨迹。")
    if not all(inside_polygon(project(sample[1:]), campus_xy) for sample in written_samples):
        raise ValueError("导出的轨迹有点位于大学边界外。")
    strictly_increasing = all(a[0] < b[0] for a, b in zip(written_samples, written_samples[1:]))
    if not strictly_increasing or written_samples[0][0] != 0 or written_samples[-1][0] != DURATION_SECONDS:
        raise ValueError("导出时间校验失败。")
    clearance = min(point_segment_distance(project(point), a, b) for point in dense_ring for a, b in zip(campus_xy, campus_xy[1:]))
    speeds = [length / (b[0] - a[0]) for length, a, b in zip(segment_lengths, written_samples, written_samples[1:])]
    node_record = lambda node_id: {"id": node_id, "latitude": coordinates[node_id][0], "longitude": coordinates[node_id][1]}
    metadata = {
        "source_url": source.get("source_url"),
        "reference_url": REFERENCE_URL,
        "coordinate_system": "WGS84",
        "requested_distance_m": REQUESTED_DISTANCE_M,
        "generated_distance_m": TOTAL_DISTANCE_M,
        "pace_seconds_per_km": PACE_SECONDS_PER_KM,
        "source": {
            "provider": "OpenStreetMap community contributors",
            "license": source.get("osm_license", "OpenStreetMap contributors, ODbL"),
            "copyright_url": "https://www.openstreetmap.org/copyright",
            "local_cache": str(Path(source_path).resolve().relative_to(BASE)) if Path(source_path).resolve().is_relative_to(BASE) else Path(source_path).name,
            "sha256": hashlib.sha256(raw_source).hexdigest(),
            "field_surveyed": False,
            "limitation": "Community map geometry, not field-surveyed or an official campus course; map accuracy is unverified.",
        },
        "campus": {
            "way_id": CAMPUS_WAY_ID,
            "url": f"https://www.openstreetmap.org/way/{CAMPUS_WAY_ID}",
            "name": campus_way.get("tags", {}).get("name"),
            "boundary_nodes_including_closure": [node_record(node_id) for node_id in campus_ids],
        },
        "loop": {
            "way_id": TRACK_WAY_ID,
            "url": f"https://www.openstreetmap.org/way/{TRACK_WAY_ID}",
            "original_node_references": len(track_way["nodes"]),
            "unique_cycle_node_count": len(cycle_ids) - 1,
            "closed_node_ids": cycle_ids,
            "closed_nodes": [node_record(node_id) for node_id in cycle_ids],
            "excluded_branch_nodes": [node_record(node_id) for node_id in excluded_ids],
            "extraction": "Undirected graph leaf pruning; connected remainder must have degree two at every node; traversal preserves the source way direction.",
            "length_m": loop_length,
            "length_method": "Sum of spherical haversine distances along original OSM node pairs",
            "earth_radius_m": EARTH_RADIUS_M,
        },
        "route": {
            "file": "campus-track.csv",
            "requested_distance_m": REQUESTED_DISTANCE_M,
            "generated_distance_m": TOTAL_DISTANCE_M,
            "modeled_polyline_distance_m": TOTAL_DISTANCE_M,
            "duration_seconds": DURATION_SECONDS,
            "pace_seconds_per_km": PACE_SECONDS_PER_KM,
            "speed_m_per_second": 1000 / PACE_SECONDS_PER_KM,
            "sample_interval_seconds": SAMPLE_INTERVAL_SECONDS,
            "final_interval_seconds": times[-1] - times[-2],
            "sample_count": len(samples),
            "complete_laps": math.floor(TOTAL_DISTANCE_M / loop_length),
            "final_partial_lap_m": TOTAL_DISTANCE_M % loop_length,
            "interpolation": "Uniform traveled distance on the unchanged OSM loop, using great-circle interpolation within each source edge; no added offsets or jitter.",
            "start": {"elapsed_seconds": written_samples[0][0], "latitude": written_samples[0][1], "longitude": written_samples[0][2]},
            "end": {"elapsed_seconds": written_samples[-1][0], "latitude": written_samples[-1][1], "longitude": written_samples[-1][2]},
            "altitude_m": 0,
            "altitude_source": "Placeholder, not a measured elevation",
        },
        "validation": {
            "unique_simple_cycle": True,
            "campus_boundary_is_simple_closed_polygon": True,
            "all_cycle_vertices_inside_campus": True,
            "cycle_edges_do_not_intersect_campus_boundary": True,
            "all_cycle_samples_at_most_1m_apart_inside_campus": True,
            "all_csv_samples_inside_campus": True,
            "approximate_minimum_campus_boundary_clearance_m": clearance,
            "boundary_check_projection": "Local equirectangular projection centered on the OSM campus polygon",
            "first_time_is_zero": written_samples[0][0] == 0,
            "strictly_increasing_time": strictly_increasing,
            "duration_error_seconds": written_samples[-1][0] - TOTAL_DISTANCE_M * PACE_SECONDS_PER_KM / 1000,
            "csv_adjacent_haversine_distance_m": sampled_length,
            "csv_sampling_shortfall_m": shortfall,
            "csv_sampling_error_limit_m": sampling_error_limit,
            "csv_adjacent_distance_exceeds_requested": sampled_length >= REQUESTED_DISTANCE_M,
            "csv_sampling_relative_shortfall": shortfall / TOTAL_DISTANCE_M,
            "sampling_error_explanation": "Between 1-second samples, a straight haversine chord can cut across an intervening source vertex; the modeled distance along the OSM polyline is 6020 m.",
            "csv_adjacent_speed_range_m_per_second": [min(speeds), max(speeds)],
            "csv_coordinate_decimal_places": 10,
        },
    }
    svg = preview_svg(campus, ring, written_samples[0][1:], written_samples[-1][1:], project, metadata)
    return csv_content, svg, metadata


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE, help="已保存的 OSM WGS84 JSON；不会联网")
    args = parser.parse_args(argv)
    try:
        csv_content, svg, metadata = build(args.source)
        # 仅在结构、边界、采样与误差全部核验后写出三个结果文件。
        (BASE / "campus-track.csv").write_text(csv_content, encoding="utf-8", newline="")
        (BASE / "campus-route-preview.svg").write_text(svg, encoding="utf-8", newline="")
        (BASE / "campus-route.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8", newline="")
        print(f"已生成本地路线：闭环 {metadata['loop']['length_m']:.3f} 米；6020 米 / 1926.4 秒；{metadata['route']['sample_count']} 个点。")
        print(f"CSV 相邻点球面距离 {metadata['validation']['csv_adjacent_haversine_distance_m']:.6f} 米；转角采样截短 {metadata['validation']['csv_sampling_shortfall_m']:.6f} 米。")
        print("来源为 OpenStreetMap 社区地图，未现场测绘。没有连接设备或启动回放。")
        return 0
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"未生成路线：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
