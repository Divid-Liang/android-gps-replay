"""Offline, conservative parsers for the fixed school-running UI.

This module reads saved XML/OCR only.  It does not connect to a device or click
anything.  Unknown or ambiguous screens never count as a completed goal.
"""
from __future__ import annotations

import math
from pathlib import Path
import re
import types
import unicodedata
import xml.etree.ElementTree as ET


PACKAGE = "com.gkid.crazyrope"
_OCR_HELPER = None
GOAL_WHEEL_VALUES_M = (500, 1000, 2000, 3000, 4000, 5000, 6000)


def parse_xml(source: bytes | str) -> ET.Element:
    """Parse one complete UIAutomator XML document; malformed input fails."""
    if not isinstance(source, (bytes, str)):
        raise ValueError("界面 XML 必须是文本或字节。")
    try:
        root = ET.fromstring(source)
    except (ET.ParseError, ValueError) as exc:
        raise ValueError("无法解析界面 XML。") from exc
    if root.tag not in {"hierarchy", "node"}:
        raise ValueError("不是预期的界面 XML。")
    return root


def _resource_id(value: str) -> str:
    return value if ":id/" in value else f"{PACKAGE}:id/{value}"


def _one_by_id(root: ET.Element, name: str) -> ET.Element:
    expected = _resource_id(name)
    nodes = [node for node in root.iter() if node.get("resource-id") == expected]
    if len(nodes) != 1:
        raise ValueError(f"界面字段 {name} 缺失或不唯一。")
    node = nodes[0]
    if node.get("package", PACKAGE) != PACKAGE:
        raise ValueError("界面字段来自其他应用。")
    return node


def _number(text: str, *, denominator: bool = False) -> float:
    text = unicodedata.normalize("NFKC", text).strip()
    pattern = r"/\s*(\d+(?:\.\d+)?)" if denominator else r"(\d+(?:\.\d+)?)"
    match = re.fullmatch(pattern, text)
    if not match:
        raise ValueError("校园进度数字格式不正确。")
    result = float(match.group(1))
    if not math.isfinite(result) or result < 0 or (denominator and result <= 0):
        raise ValueError("校园进度数字超出范围。")
    return result


def campus_progress(root: ET.Element) -> dict:
    """Read each progress pair inside its own target container, never globally."""
    values = []
    for name in ("target_0", "target_1"):
        container = _one_by_id(root, name)
        actual = _number(_one_by_id(container, "tv_target_value1").get("text", ""))
        goal = _number(
            _one_by_id(container, "tv_target_value2").get("text", ""),
            denominator=True,
        )
        if actual > goal:
            raise ValueError("校园进度大于对应目标，请人工核实。")
        values.append((actual, goal))
    (total, total_goal), (today, daily_limit) = values
    return {
        "today_km": today,
        "daily_limit_km": daily_limit,
        "total_km": total,
        "total_goal_km": total_goal,
    }


def find_node_center(
    root: ET.Element, resource_id: str | None = None, text: str | None = None
) -> tuple[int, int]:
    """Return the center of exactly one enabled node matching all selectors."""
    if resource_id is None and text is None:
        raise ValueError("需要界面字段或精确文字。")
    expected_id = _resource_id(resource_id) if resource_id is not None else None
    matches = [
        node for node in root.iter()
        if node.get("enabled") == "true"
        and (expected_id is None or node.get("resource-id") == expected_id)
        and (text is None or node.get("text") == text)
    ]
    if len(matches) != 1:
        raise ValueError("可操作界面字段缺失或不唯一。")
    match = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", matches[0].get("bounds", ""))
    if not match:
        raise ValueError("界面字段坐标格式不正确。")
    left, top, right, bottom = map(int, match.groups())
    if right <= left or bottom <= top:
        raise ValueError("界面字段没有有效面积。")
    return ((left + right) // 2, (top + bottom) // 2)


def _normal(text: str) -> str:
    result = unicodedata.normalize("NFKC", str(text)).translate(str.maketrans({
        "’": "'", "′": "'", "‘": "'", "“": '"', "”": '"', "″": '"',
        "，": ",", "。": ".", "\u200b": "", "\ufeff": "",
    }))
    return re.sub(r"\s+", "", result)


def _ocr_text(result: dict) -> str:
    if not isinstance(result, dict):
        return ""
    if isinstance(result.get("text"), str):
        return _normal(result["text"])
    return _normal(" ".join(
        str(line.get("text", "")) for line in result.get("lines", [])
        if isinstance(line, dict)
    ))


def _region_tokens(result: dict, box: tuple[float, float, float, float]) -> list[str] | None:
    """Read OCR words by their centers; coordinates in normalized screenshot."""
    try:
        width, height = float(result["width"]), float(result["height"])
        if not all(math.isfinite(n) and n > 0 for n in (width, height)):
            return None
        selected = []
        for line_index, line in enumerate(result["lines"]):
            row = []
            for word in line["words"]:
                x, y, w, h = (float(word[key]) for key in ("x", "y", "width", "height"))
                if not all(math.isfinite(n) for n in (x, y, w, h)) or w <= 0 or h <= 0:
                    return None
                center_x, center_y = (x + w / 2) / width, (y + h / 2) / height
                if box[0] <= center_x <= box[2] and box[1] <= center_y <= box[3]:
                    row.append((x, str(word["text"])))
            if row:
                selected.append((min(float(w["y"]) for w in line["words"]), line_index,
                                 [value for _, value in sorted(row)]))
        return [value for _, _, row in sorted(selected) for value in row]
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _region(result: dict, box: tuple[float, float, float, float]) -> str | None:
    words = _region_tokens(result, box)
    return _normal("".join(words)) if words is not None else None


def selected_goal_m(ocr_result: dict) -> int | None:
    """Read only the wheel's selected row (720x1280 y552..657), in meters."""
    words = _region_tokens(ocr_result, (190 / 720, 552 / 1280, 525 / 720, 657 / 1280))
    if words is None or sum(bool(re.search(r"\d", _normal(word))) for word in words) != 1:
        return None
    text = _normal("".join(words))
    # Windows en-US OCR reads the unit 米 as '*' in the saved 500 m fixture.
    match = re.fullmatch(r"([1-9]\d{0,5})(?:米|[mM*])?", text)
    if not match:
        return None
    value = int(match.group(1))
    return value if value <= 200000 else None


def goal_picker_start(root: ET.Element) -> tuple[int, int]:
    """Validate the observed 720x1280 distance-wheel layout before a wheel tap."""
    title = _one_by_id(root, "titlebar_tv_title")
    wheel = _one_by_id(root, "wheel_view")
    start = _one_by_id(root, "tv_start")
    if (title.get("text") != "设定目标" or start.get("text") != "开始"
            or wheel.get("bounds") != "[204,336][516,873]"
            or wheel.get("enabled") != "true"
            or start.get("bounds") != "[202,1100][518,1192]"):
        raise ValueError("目标滚轮布局与已核验页面不同。")
    return find_node_center(root, resource_id="tv_start", text="开始")


def goal_picker_step(current_m: int, target_m: int) -> tuple[int, int, int]:
    """Take one observed adjacent row only; unknown selections never scroll."""
    if target_m not in GOAL_WHEEL_VALUES_M[2:] or current_m not in GOAL_WHEEL_VALUES_M:
        raise ValueError("目标滚轮当前值未知，请本人选择500米或2至6公里后重试。")
    current = GOAL_WHEEL_VALUES_M.index(current_m)
    target = GOAL_WHEEL_VALUES_M.index(target_m)
    if current == target:
        raise ValueError("目标已经选中，无需移动滚轮。")
    direction = 1 if target > current else -1
    return 360, (709 if direction > 0 else 505), GOAL_WHEEL_VALUES_M[current + direction]


def _matched_distance_m(text: str, pattern: str) -> int | None:
    matches = re.findall(pattern, text)
    if len(matches) != 1:
        return None
    number, unit = matches[0]
    meters = float(number) * (1000 if unit in {"公里", "千米"} else 1)
    if not math.isfinite(meters) or not meters.is_integer() or not 0 < meters <= 200000:
        return None
    return int(meters)


def goal_reached_distance_m(zh_ocr_result: dict) -> int | None:
    return _matched_distance_m(_ocr_text(zh_ocr_result),
                              r"恭喜你达成了([0-9]+(?:\.[0-9]+)?)(公里|千米|米)跑步目标")


def target_option_distance_m(zh_ocr_result: dict) -> int | None:
    text = re.sub(r"以目标距离\(([0-9]+(?:\.[0-9]+)?)(公里|千米|米)\)结束",
                  r"以目标距离\1\2结束", _ocr_text(zh_ocr_result))
    return _matched_distance_m(text,
                              r"以目标距离([0-9]+(?:\.[0-9]+)?)(公里|千米|米)结束")


def classify_finish_screen(zh_ocr_result: dict) -> str:
    """Recognize only screens with several specific, agreeing text markers."""
    text = _ocr_text(zh_ocr_result)
    signatures = (
        ("daily_goal", ("运动目标", "今日目标已达成", "查看目标", "今日打卡")),
        ("finish_options", ("结束运动", "以目标距离", "以实际距离", "确定")),
        ("goal_reached", ("恭喜你达成了", "跑步目标", "结束户外跑", "继续", "结束")),
        ("summary", ("本次跑步已结束", "平均配速", "查看报告")),
    )
    found = [kind for kind, markers in signatures if all(marker in text for marker in markers)]
    # Daily-goal modal may overlay the summary.  Its full marker set takes precedence.
    if "daily_goal" in found:
        return "daily_goal"
    return found[0] if len(found) == 1 else "unknown"


def summary_metrics(en_ocr_result: dict) -> dict:
    """Read the finished-run card, whose fields are below the running layout.

    All fields are None if the card is incomplete/ambiguous.  In particular,
    numbers in the running screen's upper/middle regions are not accepted.
    """
    empty = {"distance_km": None, "elapsed": None, "average_pace": None}
    distance = _region(en_ocr_result, (.05, .49, .30, .57))
    pace = _region(en_ocr_result, (.08, .68, .30, .74))
    elapsed = _region(en_ocr_result, (.38, .68, .64, .74))
    calories = _region(en_ocr_result, (.72, .68, .90, .74))
    if None in (distance, pace, elapsed, calories):
        return empty
    if not re.fullmatch(r"\d+\.\d{2}", distance):
        return empty
    if not re.fullmatch(r"\d{1,3}:[0-5]\d", elapsed):
        return empty
    pace_match = re.fullmatch(r"(\d{1,2})[':]([0-5]\d)[\"']?", pace)
    if not pace_match or not re.fullmatch(r"\d+(?:\.\d+)?", calories):
        return empty
    distance_value = float(distance)
    if not math.isfinite(distance_value) or distance_value <= 0:
        return empty
    pace_minutes, pace_seconds = map(int, pace_match.groups())
    if pace_minutes * 60 + pace_seconds == 0:
        return empty
    return {
        "distance_km": distance_value,
        "elapsed": elapsed,
        "average_pace": f"{pace_minutes}:{pace_seconds:02d}",
    }


def recognize(path: str | Path, language: str = "en-US") -> dict:
    """Use the existing local Windows OCR helper; never contacts a device."""
    global _OCR_HELPER
    image_path = Path(path).resolve(strict=True)
    if _OCR_HELPER is None:
        helper_path = Path(__file__).resolve().parent / "setup-cache" / "read_run_ocr.py"
        module = types.ModuleType("_oneclick_offline_ocr")
        module.__file__ = str(helper_path)
        exec(compile(helper_path.read_text(encoding="utf-8"), str(helper_path), "exec"), module.__dict__)
        _OCR_HELPER = module
    return _OCR_HELPER.recognize(image_path, language)
