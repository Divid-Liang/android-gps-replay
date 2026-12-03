#!/usr/bin/env python3
"""在本地预览 CSV 轨迹，或通过标准 Android Emulator 控制台回放 GPS。"""

from __future__ import annotations

import argparse
import bisect
import csv
import math
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import emulator_console


@dataclass(frozen=True)
class Point:
    elapsed_seconds: float
    latitude: float
    longitude: float
    altitude_m: float = 0.0


def _finite_number(value: object, label: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label}必须是有效数字。") from exc
    if not math.isfinite(number):
        raise ValueError(f"{label}必须是有限数字。")
    return number


def _validate_point(point: Point, label: str = "轨迹点") -> None:
    elapsed = _finite_number(point.elapsed_seconds, f"{label}的时间")
    latitude = _finite_number(point.latitude, f"{label}的纬度")
    longitude = _finite_number(point.longitude, f"{label}的经度")
    _finite_number(point.altitude_m, f"{label}的海拔")
    if elapsed < 0:
        raise ValueError(f"{label}的时间不能为负。")
    if not -90 <= latitude <= 90:
        raise ValueError(f"{label}的纬度必须在 -90 到 90 之间。")
    if not -180 <= longitude <= 180:
        raise ValueError(f"{label}的经度必须在 -180 到 180 之间。")


def load_route(path: str | Path) -> list[Point]:
    """读取并校验以秒计时的 UTF-8 CSV 轨迹。"""
    points: list[Point] = []
    required = {"elapsed_seconds", "latitude", "longitude"}
    allowed = required | {"altitude_m"}
    try:
        with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            headers = reader.fieldnames
            if not headers or not required.issubset(headers):
                raise ValueError("CSV 表头必须包含 elapsed_seconds,latitude,longitude。")
            if len(set(headers)) != len(headers):
                raise ValueError("CSV 表头存在重复列名。")
            unexpected = set(headers) - allowed
            if unexpected:
                raise ValueError("CSV 含有不支持的列：" + ", ".join(sorted(unexpected)))
            for row in reader:
                label = f"CSV 第 {reader.line_num} 行"
                if None in row:
                    raise ValueError(f"{label}的字段数超过表头。")
                point = Point(
                    _finite_number(row.get("elapsed_seconds"), f"{label}的时间"),
                    _finite_number(row.get("latitude"), f"{label}的纬度"),
                    _finite_number(row.get("longitude"), f"{label}的经度"),
                    _finite_number(row.get("altitude_m", "0"), f"{label}的海拔"),
                )
                _validate_point(point, label)
                if not points and point.elapsed_seconds != 0:
                    raise ValueError("轨迹首个时间必须是 0 秒。")
                if points and point.elapsed_seconds <= points[-1].elapsed_seconds:
                    raise ValueError(f"{label}的时间必须大于前一行，不能重复或倒退。")
                points.append(point)
    except (OSError, UnicodeError, csv.Error) as exc:
        raise ValueError(f"无法读取轨迹文件：{exc}") from exc
    if len(points) < 2:
        raise ValueError("轨迹至少需要两个有效点。")
    return points


def interpolate(points: Sequence[Point], t: float) -> Point:
    """按时间线性插值；越过日期变更线时，经度采用最短方向。"""
    if len(points) < 2:
        raise ValueError("插值至少需要两个轨迹点。")
    elapsed = _finite_number(t, "插值时间")
    if elapsed <= points[0].elapsed_seconds:
        return points[0]
    if elapsed >= points[-1].elapsed_seconds:
        return points[-1]
    index = bisect.bisect_right([point.elapsed_seconds for point in points], elapsed)
    left, right = points[index - 1], points[index]
    span = right.elapsed_seconds - left.elapsed_seconds
    if span <= 0:
        raise ValueError("轨迹时间必须严格递增。")
    fraction = (elapsed - left.elapsed_seconds) / span
    longitude_delta = (right.longitude - left.longitude + 180.0) % 360.0 - 180.0
    longitude = (left.longitude + fraction * longitude_delta + 180.0) % 360.0 - 180.0
    return Point(
        elapsed,
        left.latitude + fraction * (right.latitude - left.latitude),
        longitude,
        left.altitude_m + fraction * (right.altitude_m - left.altitude_m),
    )


def _coordinate_text(value: float) -> str:
    result = f"{value:.10f}".rstrip("0").rstrip(".")
    return "0" if result == "-0" else result


def _validate_gps_options(
    speed_mps: float | None, satellites: int | None,
) -> tuple[float | None, int | None]:
    speed = None if speed_mps is None else _finite_number(speed_mps, "GPS 速度")
    if speed is not None and speed < 0:
        raise ValueError("GPS 速度不能为负，单位为米/秒。")
    if speed is not None and not math.isfinite(speed / 0.5144444444444445):
        raise ValueError("GPS 速度过大，换算为节后必须仍是有限数字。")
    if satellites is not None and (
        isinstance(satellites, bool) or not isinstance(satellites, int)
        or not 1 <= satellites <= 12
    ):
        raise ValueError("GPS 卫星数必须是 1 到 12 之间的整数。")
    if speed is not None and satellites is None:
        satellites = 8
    return speed, satellites


def geo_command(
    adb: str, serial: str, point: Point, *,
    speed_mps: float | None = None, satellites: int | None = None,
) -> list[str]:
    """构造标准 GPS 命令；可选速度换算为控制台要求的节。"""
    if not adb:
        raise ValueError("没有指定 adb 程序。")
    if re.fullmatch(r"emulator-\d+", serial) is None:
        raise ValueError("只支持 emulator-数字 格式的标准 Android Emulator。")
    _validate_point(point)
    speed, satellite_count = _validate_gps_options(speed_mps, satellites)
    command = [
        str(adb), "-s", serial, "emu", "geo", "fix",
        _coordinate_text(point.longitude),
        _coordinate_text(point.latitude),
        _coordinate_text(point.altitude_m),
    ]
    if satellite_count is not None:
        command.append(str(satellite_count))
    if speed is not None:
        command.append(_coordinate_text(speed / 0.5144444444444445))
    return command


def run_adb(args: Sequence[str], timeout: float = 10.0) -> str:
    """执行一次 adb；非零退出、超时和控制台 KO 均立即报错。"""
    seconds = _finite_number(timeout, "adb 超时秒数")
    if seconds <= 0:
        raise ValueError("adb 超时秒数必须大于 0。")
    if not args:
        raise ValueError("adb 命令不能为空。")
    if emulator_console.is_console_command(args):
        return emulator_console.run_console_command(args, timeout=seconds)
    try:
        completed = subprocess.run(
            list(args), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=seconds,
            check=False, shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"adb 操作超过 {seconds:g} 秒，已停止回放。") from exc
    except OSError as exc:
        raise RuntimeError(f"无法执行 adb：{exc}") from exc
    output = "\n".join(part.strip() for part in (completed.stdout, completed.stderr) if part.strip())
    if completed.returncode != 0:
        raise RuntimeError(f"adb 操作失败（退出码 {completed.returncode}）：{output or '没有错误说明'}")
    if re.search(r"^\s*KO(?:\s|:|$)", output, flags=re.MULTILINE | re.IGNORECASE):
        raise RuntimeError(f"模拟器控制台拒绝了命令：{output}")
    return output


def list_emulators(adb: str) -> list[str]:
    """仅返回状态为 device 的标准 Emulator 序列号。"""
    output = run_adb([adb, "devices", "-l"])
    serials: list[str] = []
    for line in output.splitlines():
        fields = line.split()
        if (len(fields) >= 2 and fields[1] == "device"
                and re.fullmatch(r"emulator-\d+", fields[0])
                and fields[0] not in serials):
            serials.append(fields[0])
    return serials


def _probe_emulator(adb: str, serial: str) -> str:
    output = run_adb([adb, "-s", serial, "emu", "avd", "name"])
    names = [line.strip() for line in output.splitlines() if line.strip() and line.strip() != "OK"]
    if not names:
        raise RuntimeError("模拟器没有返回 AVD 名称，无法确认其支持标准 Emulator 控制台。")
    return names[0]


def _log_point(point: Point) -> None:
    print(
        f"  {point.elapsed_seconds:8.2f} 秒  "
        f"纬度 {point.latitude:.7f}  经度 {point.longitude:.7f}  "
        f"海拔 {point.altitude_m:.2f} 米",
        flush=True,
    )


def replay(
    points: Sequence[Point], adb: str, serial: str, interval: float = 1.0, *,
    speed_mps: float | None = None, satellites: int | None = None,
) -> None:
    """按单调时钟回放；命令较慢时跳过过时采样，不集中补发。"""
    tick = _finite_number(interval, "回放间隔")
    if not 0.2 <= tick <= 30:
        raise ValueError("回放间隔必须在 0.2 到 30 秒之间。")
    speed, satellite_count = _validate_gps_options(speed_mps, satellites)
    gps_options = {}
    if speed is not None:
        gps_options["speed_mps"] = speed
    if satellite_count is not None:
        gps_options["satellites"] = satellite_count
    if len(points) < 2 or points[0].elapsed_seconds != 0:
        raise ValueError("轨迹至少需要两个点，且必须从 0 秒开始。")
    previous_time = -1.0
    for point in points:
        _validate_point(point)
        if point.elapsed_seconds <= previous_time:
            raise ValueError("轨迹时间必须严格递增。")
        previous_time = point.elapsed_seconds
    duration = points[-1].elapsed_seconds
    started = time.monotonic()
    current = points[0]
    run_adb(geo_command(adb, serial, current, **gps_options))
    _log_point(current)
    next_deadline = started + tick
    while current.elapsed_seconds < duration:
        deadline = min(next_deadline, started + duration)
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)
        elapsed = min(duration, max(0.0, time.monotonic() - started))
        current = interpolate(points, elapsed)
        run_adb(geo_command(adb, serial, current, **gps_options))
        _log_point(current)
        next_deadline = started + (math.floor((time.monotonic() - started) / tick) + 1) * tick


def _interval_argument(value: str) -> float:
    try:
        interval = _finite_number(value, "回放间隔")
        if not 0.2 <= interval <= 30:
            raise ValueError("回放间隔必须在 0.2 到 30 秒之间。")
        return interval
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _speed_argument(value: str) -> float:
    try:
        speed, _ = _validate_gps_options(value, None)
        return speed
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _satellites_argument(value: str) -> int:
    try:
        satellites = int(value)
        _validate_gps_options(None, satellites)
        return satellites
    except ValueError as exc:
        raise argparse.ArgumentTypeError("GPS 卫星数必须是 1 到 12 之间的整数。") from exc


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="本地 CSV GPS 轨迹预览与标准 Android Emulator 回放工具。",
        epilog="默认只预览文件；只有 --play 才发送位置。--list-devices 会查询本机 adb。",
    )
    parser.add_argument("route", nargs="?", help="UTF-8 CSV 轨迹文件")
    parser.add_argument("--adb", default=shutil.which("adb"), help="adb 或 adb.exe 的路径")
    parser.add_argument("--device", help="模拟器序列号，例如 emulator-5554")
    parser.add_argument("--play", action="store_true", help="向选定的标准 Android Emulator 回放")
    parser.add_argument("--interval", type=_interval_argument, default=1.0, help="采样间隔秒数，0.2 到 30，默认 1")
    parser.add_argument("--speed-mps", type=_speed_argument, help="可选 GPS 速度，有限非负米/秒；设置时默认 8 颗卫星")
    parser.add_argument("--satellites", type=_satellites_argument, help="可选 GPS 卫星数，1 到 12 的整数")
    parser.add_argument("--list-devices", action="store_true", help="查询可用的标准 Android Emulator 后退出")
    return parser


def _require_adb(adb: str | None) -> str:
    if not adb:
        raise ValueError("找不到 adb。请安装 Android SDK Platform-Tools，或用 --adb 指定 adb.exe 路径。")
    return adb


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.list_devices:
            serials = list_emulators(_require_adb(args.adb))
            if serials:
                print("可用的标准 Android Emulator：")
                for serial in serials:
                    print(f"  {serial}")
            else:
                print("没有找到已启动且可连接的标准 Android Emulator。")
            return 0
        if not args.route:
            parser.print_help()
            print("\nCSV 示例（时间单位为秒，经纬度为十进制度）：")
            print("elapsed_seconds,latitude,longitude,altitude_m\n0,31.230400,121.473700,5\n10,31.230500,121.473800,5")
            print("\n预览示例：python gps_replay.py demo_route.csv")
            return 0
        points = load_route(args.route)
        duration = points[-1].elapsed_seconds
        print(f"轨迹已校验：{len(points)} 个点，时长 {duration:g} 秒，采样间隔 {args.interval:g} 秒。")
        if not args.play:
            print("预览模式：仅在本地读取文件，没有执行 adb。")
            print("起点：")
            _log_point(points[0])
            print("终点：")
            _log_point(points[-1])
            print("需要本地模拟器回放时，添加 --play；按 Ctrl+C 可停止。")
            return 0
        adb = _require_adb(args.adb)
        serials = list_emulators(adb)
        if args.device:
            if args.device not in serials:
                raise ValueError("指定设备不是已连接的标准 Android Emulator；可用 --list-devices 查看。")
            serial = args.device
        elif len(serials) == 1:
            serial = serials[0]
        elif not serials:
            raise ValueError("没有可用的标准 Android Emulator。请先启动 Android Studio 的虚拟设备。")
        else:
            raise ValueError("检测到多个模拟器，请用 --device 指定一个：" + ", ".join(serials))
        name = _probe_emulator(adb, serial)
        print(f"开始向 {serial}（{name}）回放 GPS，按 Ctrl+C 停止。")
        gps_options = {}
        if args.speed_mps is not None:
            gps_options["speed_mps"] = args.speed_mps
        if args.satellites is not None:
            gps_options["satellites"] = args.satellites
        replay(points, adb, serial, args.interval, **gps_options)
        print("回放完成，已发送最后一个位置点。")
        return 0
    except KeyboardInterrupt:
        print("\n已停止回放。")
        return 130
    except (ValueError, RuntimeError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
