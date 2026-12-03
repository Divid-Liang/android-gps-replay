"""Per-instance pace settings and immutable local campus-route snapshots.

This module performs local file operations only.  It never connects to Android.
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import tempfile
import unicodedata
import uuid

from gps_replay import Point, load_route


SCHEMA_VERSION = 2
DEFAULT_PACE = 320
MIN_PACE = 198
MAX_PACE = 600
TARGET_DISTANCE_M = 6000
GENERATED_DISTANCE_M = 6020
DISTANCE_CHOICES_M = (2000, 3000, 4000, 5000, 6000)
DISTANCE_BUFFER_M = 20
EARTH_RADIUS_M = 6371008.8
SOURCE_DURATION_SECONDS = 1926.4
_LOCKS = ("oneclick-run.lock", "campus-replay.lock")


def _seconds(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("配速秒数必须是整数。")
    try:
        number = float(value)
    except (ValueError, OverflowError) as exc:
        raise ValueError("配速秒数无效。") from exc
    if not math.isfinite(number) or not number.is_integer() or not MIN_PACE <= number <= MAX_PACE:
        raise ValueError("校园配速须在 3:18 到 10:00 /公里之间。")
    return int(number)


def parse_pace(value) -> int:
    """Parse minutes:seconds (or an integer seconds value), enforcing campus bounds."""
    if isinstance(value, str):
        text = unicodedata.normalize("NFKC", value).strip()
        match = re.fullmatch(r"(\d{1,2}):([0-5]\d)", text)
        if not match:
            raise ValueError("配速请填写分:秒，例如 5:20。")
        minutes, seconds = map(int, match.groups())
        return _seconds(minutes * 60 + seconds)
    return _seconds(value)


def format_pace(seconds) -> str:
    value = _seconds(seconds)
    return f"{value // 60}:{value % 60:02d}"


def _distance_m(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("目标路程须为2、3、4、5或6公里。")
    try:
        number = float(value)
    except (ValueError, OverflowError) as exc:
        raise ValueError("目标路程无效。") from exc
    if not math.isfinite(number) or not number.is_integer() or number not in DISTANCE_CHOICES_M:
        raise ValueError("目标路程须为2、3、4、5或6公里。")
    return int(number)


def parse_distance(value) -> int:
    """Accept integer metres, or a supported kilometre label used in the UI."""
    if isinstance(value, str):
        text = unicodedata.normalize("NFKC", value).strip().lower()
        match = re.fullmatch(r"([2-6])(?:\s*(?:公里|km))?", text)
        if not match:
            raise ValueError("目标路程请选择2、3、4、5或6公里。")
        return _distance_m(int(match.group(1)) * 1000)
    return _distance_m(value)


def format_distance(distance_m) -> str:
    return f"{_distance_m(distance_m) // 1000}公里"


def _base(base) -> Path:
    result = Path(base).resolve(strict=True)
    if not result.is_dir():
        raise ValueError("实例目录不存在。")
    return result


def _inside(base: Path, path) -> Path:
    candidate = Path(path)
    result = (candidate if candidate.is_absolute() else base / candidate).resolve()
    try:
        result.relative_to(base)
    except ValueError as exc:
        raise ValueError("文件路径不属于当前实例。") from exc
    return result


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise ValueError(f"无法读取有效的 {path.name}，请检查文件。") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} 必须是 JSON 对象。")
    return value


def _settings(pace: int, distance_m: int = TARGET_DISTANCE_M) -> dict:
    return {"schema_version": SCHEMA_VERSION, "pace_seconds_per_km": pace,
            "pace_text": format_pace(pace), "distance_m": _distance_m(distance_m)}


def load_settings(base) -> dict:
    directory = _base(base)
    path = directory / "run_settings.json"
    if not path.exists():
        if path.is_symlink():
            raise ValueError("配速配置不能是损坏的符号链接。")
        return _settings(DEFAULT_PACE)
    if path.is_symlink():
        raise ValueError("配速配置不能是符号链接。")
    value = _read_json(path)
    version = value.get("schema_version")
    if type(version) is not int or version not in (1, SCHEMA_VERSION):
        raise ValueError("不支持的配速配置版本。")
    allowed = {"schema_version", "pace_seconds_per_km", "pace_text"}
    if version == SCHEMA_VERSION:
        allowed.add("distance_m")
    if set(value) - allowed:
        raise ValueError("配速配置含未知字段。")
    pace = _seconds(value.get("pace_seconds_per_km"))
    if "pace_text" in value and parse_pace(value["pace_text"]) != pace:
        raise ValueError("配速配置的文字与秒数不一致。")
    distance_m = TARGET_DISTANCE_M if version == 1 else _distance_m(value.get("distance_m"))
    return _settings(pace, distance_m)


def _not_busy(base: Path):
    if any((base / name).exists() or (base / name).is_symlink() for name in _LOCKS):
        raise ValueError("此实例已有运行任务，请结束后再修改配速。")


def _json_bytes(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def save_settings(base, pace_text, distance_m=None) -> dict:
    directory = _base(base)
    _not_busy(directory)
    selected_distance = load_settings(directory)["distance_m"] if distance_m is None else _distance_m(distance_m)
    result = _settings(parse_pace(pace_text), selected_distance)
    destination = directory / "run_settings.json"
    if destination.is_symlink():
        raise ValueError("配速配置不能是符号链接。")
    descriptor, temporary_name = tempfile.mkstemp(prefix=".run-settings-", suffix=".tmp", dir=directory)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(_json_bytes(result))
            stream.flush()
            os.fsync(stream.fileno())
        _not_busy(directory)
        os.replace(temporary, destination)
    finally:
        if temporary.exists():
            temporary.unlink()
    return result


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _same_number(actual, expected) -> bool:
    if isinstance(actual, bool) or not isinstance(actual, (int, float)):
        return False
    try:
        return math.isfinite(actual) and math.isclose(actual, expected, rel_tol=1e-12, abs_tol=1e-8)
    except (OverflowError, TypeError):
        return False


def _source(base: Path):
    route_path = _inside(base, base / "campus-track.csv")
    metadata_path = _inside(base, base / "campus-route.json")
    try:
        source_bytes = route_path.read_bytes()
        metadata_bytes = metadata_path.read_bytes()
        metadata = json.loads(metadata_bytes.decode("utf-8-sig"))
        route_meta = metadata["route"]
        expected = ((metadata["pace_seconds_per_km"], DEFAULT_PACE),
                    (route_meta["pace_seconds_per_km"], DEFAULT_PACE),
                    (metadata["requested_distance_m"], TARGET_DISTANCE_M),
                    (route_meta["requested_distance_m"], TARGET_DISTANCE_M),
                    (metadata["generated_distance_m"], GENERATED_DISTANCE_M),
                    (route_meta["generated_distance_m"], GENERATED_DISTANCE_M),
                    (route_meta["duration_seconds"], SOURCE_DURATION_SECONDS),
                    (route_meta["speed_m_per_second"], 1000 / DEFAULT_PACE))
        if any(not _same_number(actual, value) for actual, value in expected):
            raise ValueError("源路线元数据不是已核验的 6 公里 / 5:20 基准。")
        if metadata["coordinate_system"] != "WGS84" or route_meta["file"] != "campus-track.csv":
            raise ValueError("源路线坐标系或文件名不匹配。")
        points = load_route(route_path)
        if source_bytes != route_path.read_bytes():
            raise ValueError("源路线读取期间发生变化。")
        if len(points) != route_meta["sample_count"] or not _same_number(points[-1].elapsed_seconds, SOURCE_DURATION_SECONDS):
            raise ValueError("源路线点数或终点时间不匹配。")
        for point, key in ((points[0], "start"), (points[-1], "end")):
            if not all(_same_number(getattr(point, field), route_meta[key][field])
                       for field in ("elapsed_seconds", "latitude", "longitude")):
                raise ValueError("源路线起止点与元数据不匹配。")
    except (OSError, KeyError, TypeError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("无法读取已核验的源路线及其元数据。") from exc
    return source_bytes, metadata_bytes, points


def retime_points(points: list[Point], pace_seconds, base_pace_seconds=DEFAULT_PACE) -> list[Point]:
    """Scale an explicitly known source pace.  Does not infer an arbitrary CSV's pace."""
    pace = _seconds(pace_seconds)
    baseline = _seconds(base_pace_seconds)
    if len(points) < 2 or points[0].elapsed_seconds != 0:
        raise ValueError("基准轨迹至少两点且首时间须为 0。")
    factor = pace / baseline
    result = []
    for point in points:
        values = (point.elapsed_seconds, point.latitude, point.longitude, point.altitude_m)
        if not all(isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) for value in values):
            raise ValueError("基准轨迹包含无效数字。")
        if not -90 <= point.latitude <= 90 or not -180 <= point.longitude <= 180:
            raise ValueError("基准轨迹坐标超出范围。")
        elapsed = point.elapsed_seconds * factor
        if not math.isfinite(elapsed) or elapsed < 0 or (result and elapsed <= result[-1].elapsed_seconds):
            raise ValueError("基准轨迹时间须严格递增。")
        result.append(Point(elapsed, point.latitude, point.longitude, point.altitude_m))
    return result


def _segment_distance(first: Point, second: Point) -> float:
    lat1, lat2 = math.radians(first.latitude), math.radians(second.latitude)
    dlat = lat2 - lat1
    dlon = math.radians(second.longitude - first.longitude)
    haversine = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return EARTH_RADIUS_M * 2 * math.atan2(math.sqrt(max(0.0, min(1.0, haversine))),
                                        math.sqrt(max(0.0, 1.0 - haversine)))


def route_distance(points: list[Point]) -> float:
    """Actual adjacent-point spherical distance, separate from modeled distance."""
    return sum(_segment_distance(first, second) for first, second in zip(points, points[1:]))


def _target_points(source_points: list[Point], target_distance_m: int) -> list[Point]:
    """Keep the original 6km route; shorter runs end at distance + 20 actual m."""
    target = _distance_m(target_distance_m)
    if target == TARGET_DISTANCE_M:
        return source_points
    limit = target + DISTANCE_BUFFER_M
    total = 0.0
    for index, (first, second) in enumerate(zip(source_points, source_points[1:])):
        segment = _segment_distance(first, second)
        if segment > 0 and total + segment >= limit:
            fraction = (limit - total) / segment
            if fraction >= 1:
                return source_points[:index + 2]
            end = Point(first.elapsed_seconds + fraction * (second.elapsed_seconds - first.elapsed_seconds),
                        first.latitude + fraction * (second.latitude - first.latitude),
                        first.longitude + fraction * (second.longitude - first.longitude),
                        first.altitude_m + fraction * (second.altitude_m - first.altitude_m))
            return source_points[:index + 1] + [end]
        total += segment
    raise ValueError("基准路线长度不足以生成所选路程。")


def _check_snapshot(source_points, snapshot_points, pace):
    if len(source_points) != len(snapshot_points):
        raise ValueError("快照点数与源路线不一致。")
    factor = pace / DEFAULT_PACE
    for source, snapshot in zip(source_points, snapshot_points):
        if (source.latitude, source.longitude, source.altitude_m) != (snapshot.latitude, snapshot.longitude, snapshot.altitude_m):
            raise ValueError("快照改变了源路线坐标或海拔。")
        if not _same_number(snapshot.elapsed_seconds, source.elapsed_seconds * factor):
            raise ValueError("快照时间没有按原配速倍率缩放。")


def build_plan(base, pace_seconds=None, output_dir=None, target_distance_m=None) -> dict:
    directory = _base(base)
    saved = load_settings(directory) if pace_seconds is None or target_distance_m is None else None
    pace = saved["pace_seconds_per_km"] if pace_seconds is None else _seconds(pace_seconds)
    distance = saved["distance_m"] if target_distance_m is None else _distance_m(target_distance_m)
    source_bytes, metadata_bytes, source_points = _source(directory)
    selected_points = _target_points(source_points, distance)
    points = retime_points(selected_points, pace)
    snapshot_id = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex
    snapshot_dir = _inside(directory, output_dir if output_dir is not None else directory / "setup-cache" / "pace-plans" / snapshot_id)
    route_path = snapshot_dir / "retimed.csv"
    plan_path = snapshot_dir / "plan.json"
    if route_path.exists() or route_path.is_symlink() or plan_path.exists() or plan_path.is_symlink():
        raise ValueError("快照目录已有路线或计划，拒绝覆盖。")
    # Preserve all original coordinate/altitude strings, including their precision.
    reader = csv.DictReader(io.StringIO(source_bytes.decode("utf-8-sig"), newline=""))
    rows = list(reader)
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=reader.fieldnames, lineterminator="\n")
    writer.writeheader()
    for index, (row, point) in enumerate(zip(rows, points)):
        row["elapsed_seconds"] = format(point.elapsed_seconds, ".12f").rstrip("0").rstrip(".") or "0"
        original = source_points[index]
        if (point.latitude, point.longitude, point.altitude_m) != (original.latitude, original.longitude, original.altitude_m):
            for field in ("latitude", "longitude", "altitude_m"):
                row[field] = repr(getattr(point, field))
        writer.writerow(row)
    route_bytes = output.getvalue().encode("utf-8")
    duration = selected_points[-1].elapsed_seconds * pace / DEFAULT_PACE
    plan = {"schema_version": SCHEMA_VERSION, "base_dir": str(directory),
            "plan_path": str(plan_path), "route_path": str(route_path),
            "snapshot_path": str(snapshot_dir), "snapshot_id": snapshot_id,
            "source_sha256": _hash(source_bytes), "source_metadata_sha256": _hash(metadata_bytes),
            "route_snapshot_sha256": _hash(route_bytes), "pace_seconds_per_km": pace,
            "pace_text": format_pace(pace), "speed_mps": 1000 / pace,
            "target_distance_m": distance, "requested_distance_m": distance,
            "generated_distance_m": distance + DISTANCE_BUFFER_M,
            "route_distance_m": route_distance(selected_points),
            "target_duration_seconds": distance * pace / 1000, "replay_duration_seconds": duration,
            "replay_timeout_seconds": math.ceil(duration) + 90, "time_factor": pace / DEFAULT_PACE}
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    created = []
    try:
        with route_path.open("xb") as stream:
            created.append(route_path)
            stream.write(route_bytes)
        _check_snapshot(selected_points, load_route(route_path), pace)
        with plan_path.open("xb") as stream:
            created.append(plan_path)
            stream.write(_json_bytes(plan))
        return load_plan(directory, plan_path)
    except Exception:
        for path in reversed(created):
            path.unlink(missing_ok=True)
        raise


def load_plan(base, plan_path) -> dict:
    directory = _base(base)
    path = _inside(directory, plan_path)
    plan = _read_json(path)
    try:
        version = plan["schema_version"]
        if type(version) is not int or version not in (1, SCHEMA_VERSION):
            raise ValueError("不支持的配速快照版本。")
        if Path(plan["base_dir"]).resolve() != directory or _inside(directory, plan["plan_path"]) != path:
            raise ValueError("配速快照不属于当前实例。")
        snapshot_dir = _inside(directory, plan["snapshot_path"])
        route_path = _inside(directory, plan["route_path"])
        if snapshot_dir != path.parent or route_path != snapshot_dir / "retimed.csv":
            raise ValueError("配速快照文件路径不一致。")
        if not isinstance(plan["snapshot_id"], str) or not re.fullmatch(r"\d{8}T\d{6}-[0-9a-f]{32}", plan["snapshot_id"]):
            raise ValueError("配速快照编号无效。")
        pace = _seconds(plan["pace_seconds_per_km"])
        if plan["pace_text"] != format_pace(pace):
            raise ValueError("配速快照文字与秒数不一致。")
        source_bytes, metadata_bytes, source_points = _source(directory)
        if plan["source_sha256"] != _hash(source_bytes) or plan["source_metadata_sha256"] != _hash(metadata_bytes):
            raise ValueError("源路线已变化，拒绝使用旧快照。")
        if plan["route_snapshot_sha256"] != _hash(route_path.read_bytes()):
            raise ValueError("配速快照 SHA-256 不一致。")
        distance = TARGET_DISTANCE_M if version == 1 else _distance_m(plan["target_distance_m"])
        selected_points = _target_points(source_points, distance)
        expected = {"speed_mps": 1000 / pace, "target_distance_m": distance,
                    "requested_distance_m": distance, "target_duration_seconds": distance * pace / 1000,
                    "replay_duration_seconds": selected_points[-1].elapsed_seconds * pace / DEFAULT_PACE,
                    "time_factor": pace / DEFAULT_PACE}
        if version == SCHEMA_VERSION:
            expected.update(generated_distance_m=distance + DISTANCE_BUFFER_M,
                            route_distance_m=route_distance(selected_points))
        if any(not _same_number(plan[key], value) for key, value in expected.items()):
            raise ValueError("配速快照速度、距离或时长不一致。")
        timeout = math.ceil(expected["replay_duration_seconds"]) + 90
        if type(plan["replay_timeout_seconds"]) is not int or plan["replay_timeout_seconds"] != timeout:
            raise ValueError("配速快照超时参数不一致。")
        _check_snapshot(selected_points, load_route(route_path), pace)
    except (OSError, KeyError, TypeError) as exc:
        raise ValueError("配速快照字段缺失或不可读取。") from exc
    return plan
