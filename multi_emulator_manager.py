"""Small Chinese launcher for explicitly separated emulator instances.

Importing this module never contacts a device or opens a window. Each action
uses the selected registry directory; no account credentials are stored here.
"""
from __future__ import annotations

import ctypes
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

import run_settings
import emulator_console
import credential_store
import shared_accounts
import login_helper
import android_connection
import manager_tasks
import emulator_window
import manager_recovery
import task_pause
from manager_dashboard import dashboard_state, focus_existing_emulator


BASE = Path(__file__).resolve().parent
REGISTRY = BASE / "instances.json"
GUIDE = BASE / "多台操作说明.md"
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CURRENT_ACCOUNT_LABEL = "使用当前登录账号"
MAX_INSTANCES = 20
SHANGHAI = timezone(timedelta(hours=8))
HEALTH_STALE_SECONDS = 35
TASK_OUTPUT_CHUNK = 262144


@dataclass(frozen=True)
class Instance:
    identifier: str
    label: str
    avd_name: str
    serial: str
    directory: Path
    memory_mb: int


def parse_instances(payload, base: Path = BASE) -> list[Instance]:
    base = Path(base).resolve()
    rows = payload.get("instances") if isinstance(payload, dict) else payload
    if not isinstance(rows, list) or not rows:
        raise ValueError("实例清单为空或格式不正确。")
    result = []
    identifiers, serials, avds, directories = set(), set(), set(), set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("实例清单中有无法识别的条目。")
        identifier = str(row.get("id", ""))
        if (not re.fullmatch(r"[0-9]{2}", identifier)
                or not 1 <= int(identifier) <= MAX_INSTANCES):
            raise ValueError(f"实例编号必须为已配置的 01 至 {MAX_INSTANCES:02d}。")
        serial = str(row.get("serial", ""))
        avd = str(row.get("avd_name", ""))
        if not re.fullmatch(r"emulator-\d+", serial) or not avd:
            raise ValueError(f"实例 {identifier} 的设备编号或名称不完整。")
        expected_avd = "Codex_GPS_Test_API35" if identifier == "01" else f"Codex_GPS_Account{identifier}_API35"
        expected_serial = f"emulator-{5560 + (int(identifier) - 1) * 2}"
        if avd != expected_avd or serial != expected_serial:
            raise ValueError(f"实例 {identifier} 的设备名称或端口与已配置值不符。")
        raw_directory = row.get("directory")
        if not isinstance(raw_directory, str) or not raw_directory:
            raise ValueError(f"实例 {identifier} 缺少独立目录。")
        directory = Path(raw_directory)
        if not directory.is_absolute():
            directory = base / directory
        expected_directory = base if identifier == "01" else base / "instances" / identifier
        try:
            lexical_directory = Path(os.path.abspath(directory))
            resolved_directory = directory.resolve()
            expected_resolved = expected_directory.resolve()
        except (OSError, RuntimeError, ValueError):
            raise ValueError(f"实例 {identifier} 的目录无法安全核验。") from None
        # Keep the fixed path itself independent. Resolving both sides alone
        # would accept an 04 junction pointing at 02 when 02 is not in the list.
        if (lexical_directory != expected_directory or resolved_directory != expected_directory
                or expected_resolved != expected_directory):
            raise ValueError(f"实例 {identifier} 的目录不属于对应的独立实例。")
        directory = resolved_directory
        memory = row.get("memory_mb", 3072 if identifier == "01" else 2048)
        if isinstance(memory, bool) or not isinstance(memory, int) or memory < 512:
            raise ValueError(f"实例 {identifier} 的内存配置不正确。")
        if identifier in identifiers or serial in serials or avd in avds or directory in directories:
            raise ValueError("实例清单存在重复设备或共享目录，已停止加载。")
        identifiers.add(identifier)
        serials.add(serial)
        avds.add(avd)
        directories.add(directory)
        result.append(Instance(identifier, str(row.get("label") or f"账号{identifier}"), avd, serial, directory, memory))
    return sorted(result, key=lambda item: item.identifier)


def load_instances() -> list[Instance]:
    try:
        return parse_instances(json.loads(REGISTRY.read_text(encoding="utf-8-sig")))
    except (OSError, ValueError, TypeError) as exc:
        raise ValueError(f"无法读取模拟器清单 instances.json。\n{exc}") from exc


def available_memory_mb() -> int:
    class MemoryStatus(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_uint32), ("dwMemoryLoad", ctypes.c_uint32),
            ("ullTotalPhys", ctypes.c_uint64), ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64), ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64), ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]
    status = MemoryStatus()
    status.dwLength = ctypes.sizeof(status)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    function = kernel.GlobalMemoryStatusEx
    function.argtypes = [ctypes.POINTER(MemoryStatus)]
    function.restype = ctypes.c_int
    if not function(ctypes.byref(status)):
        raise OSError("无法读取电脑剩余内存，请稍后再试。")
    return status.ullAvailPhys // (1024 * 1024)


def find_adb(base: Path = BASE) -> str:
    """Use the same configured SDK as startup; never pick a different PATH adb."""
    try:
        settings = json.loads((Path(base) / "local_setup.json").read_text(encoding="utf-8-sig"))
        sdk = Path(os.path.expandvars(settings["sdk_root"])).expanduser().resolve()
        adb = sdk / "platform-tools" / ("adb.exe" if os.name == "nt" else "adb")
        if not adb.is_file():
            raise ValueError()
        return str(adb)
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError("本实例配置的安卓连接工具不可用，请检查本机环境配置。") from None


def adb_output(adb: str, *arguments: str) -> str:
    command = [adb, *arguments]
    if emulator_console.is_console_command(command):
        try:
            return emulator_console.run_console_command(command, timeout=12)
        except (emulator_console.ConsoleError, ValueError) as exc:
            raise ValueError(str(exc)) from exc
    result = subprocess.run([adb, *arguments], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=12,
                            creationflags=HIDDEN)
    if result.returncode:
        raise ValueError("无法检查模拟器连接，请确认安卓连接工具可用。")
    return result.stdout


def instance_port_open(instance: Instance) -> bool:
    port = int(instance.serial.split("-", 1)[1])
    for number in (port, port + 1):
        try:
            with socket.create_connection(("127.0.0.1", number), timeout=0.2):
                return True
        except OSError:
            pass
    return False


def instance_online(instance: Instance, adb: str, *, cancelled=None, on_status=None) -> bool:
    snapshot = android_connection.probe(adb, instance.serial, expected_avd=instance.avd_name, timeout=5)
    if snapshot["ready"]:
        return True
    if snapshot["code"] in {"wrong_device", "unauthorized", "adb_unavailable", "permission_denied"}:
        raise android_connection.ConnectionError(snapshot["code"], snapshot["message"])
    if snapshot["state"] != "device" and not instance_port_open(instance):
        return False
    android_connection.wait_ready(adb, instance.serial, expected_avd=instance.avd_name,
                                  timeout=30, cancelled=cancelled, on_status=on_status)
    return True


def check_launch_capacity(instance: Instance, *, cancelled=None, on_status=None) -> bool:
    if instance_online(instance, find_adb(instance.directory), cancelled=cancelled, on_status=on_status):
        return True
    available = available_memory_mb()
    required = instance.memory_mb + 2048
    if available < required:
        raise ValueError(f"暂不开更多模拟器：当前空闲约 {available / 1024:.1f} GB，"
                         f"打开{instance.label}需预留约 {required / 1024:.1f} GB。\n"
                         "请先自行关闭闲置模拟器或应用，再重试。")
    return False


def python_executable() -> str:
    executable = Path(sys.executable)
    if executable.name.lower() == "pythonw.exe":
        executable = executable.with_name("python.exe")
    if not executable.is_file():
        raise ValueError("本机Python启动文件不可用，请检查运行环境。")
    return str(executable.resolve())


def hidden_run_command(filename: Path, *, distance_m: int) -> list[str]:
    if type(distance_m) is not int or distance_m not in run_settings.DISTANCE_CHOICES_M:
        raise ValueError("距离必须从已支持的公里数中选择。")
    return [python_executable(), "-u", str(filename.resolve()), "--distance-km", str(distance_m // 1000)]


def display_output(text: str) -> str:
    if not isinstance(text, str):
        return ""
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text).strip()[-700:]


def failure_text(text: str) -> str:
    text = display_output(text)
    prefix = re.compile(r"^(?:环境检查未完成|启动未完成|定位检查未完成|需要处理|未完成)\s*[:：]\s*")
    while (match := prefix.match(text)) is not None:
        text = text[match.end():]
    return text


def diagnostic_path_line(text: str) -> bool:
    return bool(re.match(r"^(?:(?:诊断|定位诊断|错误|运行)?日志(?:文件|位置)?|诊断记录|Diagnostic log)\s*[:：]", text, re.IGNORECASE)
                or re.fullmatch(r"(?:.*?[:：]\s*)?(?:[A-Za-z]:[\\/]|/).+\.(?:log|json|txt)", text))


def read_task_output(path: Path, offset: int, pending: bytes, *, final=False):
    """Read bounded output, retaining the final tail after a large exit burst."""
    try:
        with path.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            if offset > size:
                offset, pending = 0, b""
            if final and size - offset > TASK_OUTPUT_CHUNK:
                offset, pending = size - TASK_OUTPUT_CHUNK, b""
            stream.seek(offset)
            chunk = stream.read(TASK_OUTPUT_CHUNK)
    except FileNotFoundError:
        return offset, pending, []
    lines = (pending + chunk).split(b"\n")
    pending = lines.pop()[-TASK_OUTPUT_CHUNK:]
    if final and pending:
        lines.append(pending)
        pending = b""
    return offset + len(chunk), pending, [line for raw in lines
                                         if (line := display_output(raw.decode("utf-8", "replace")))]


def result_signature(path: Path):
    try:
        if path.is_symlink() or path.stat().st_size > 2097152:
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def task_result_message(instance: Instance, *, started: float, ended: float, returncode: int,
                        distance_m: int, previous_signature, last_output="") -> tuple[str, str]:
    path = instance.directory / "oneclick-last-result.json"
    try:
        signature = result_signature(path)
        if signature is None or signature == previous_signature:
            raise ValueError()
        result = json.loads(path.read_text(encoding="utf-8-sig"))
        begin = datetime.fromisoformat(result["started_at"])
        finish = datetime.fromisoformat(result["finished_at"])
        if begin.tzinfo is None or finish.tzinfo is None:
            raise ValueError()
        if (result["serial"] != instance.serial
                or not started <= begin.timestamp() <= finish.timestamp() <= ended + 0.5
                or result["run_plan"]["target_distance_m"] != distance_m):
            raise ValueError()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        reason = failure_text(last_output)
        if returncode and reason:
            return "attention", f"未完成：{reason}（退出码{ returncode }）"
        return "attention", "任务已退出，但未找到本次有效结果，无法确认完成。请查看本实例日志。"
    state = result.get("state")
    if state == "completed" and returncode == 0 and result.get("platform_submission_verified") is True:
        return "done", "已完成" + run_settings.format_distance(distance_m) + "，校园计分已核验。"
    if state == "already_completed" and returncode == 0:
        return "done", display_output(result.get("message", "")) or "今天已达到每日目标，无需再次开始。"
    if state == "report_generated_pending_verification":
        return "attention", "训练报告已生成，校园计分待确认；可点“重新核验结果”。"
    reason = result.get("error") or result.get("message") or last_output
    reason = failure_text(reason) if isinstance(reason, str) else ""
    if result.get("cleanup_error"):
        reason += "；清理提示：" + display_output(str(result["cleanup_error"]))
    return "attention", "需要处理：" + (reason or "本次任务未确认完成，请查看本实例日志。")


def verification_result_message(instance: Instance, *, started: float, ended: float,
                                returncode: int, previous_signature, last_output=""):
    path = instance.directory / "result-verification.json"
    try:
        signature = result_signature(path)
        if signature is None or signature == previous_signature:
            raise ValueError()
        result = json.loads(path.read_text(encoding="utf-8-sig"))
        checked = datetime.fromisoformat(result["checked_at"])
        original = instance.directory / "oneclick-last-result.json"
        if (checked.tzinfo is None or not started <= checked.timestamp() <= ended + 0.5
                or result["serial"] != instance.serial
                or Path(result["original_result_path"]).resolve() != original.resolve()
                or result["original_result_sha256"] != result_signature(original)):
            raise ValueError()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        reason = failure_text(last_output)
        return "attention", ("结果核验未完成：" + reason if reason else
                             "未读到本次有效核验结果，原训练记录保留。")
    if (returncode == 0 and result.get("state") == "verified"
            and result.get("platform_submission_verified") is True):
        return "done", "已有记录的校园计分已核验；本次没有重新开始。"
    return "attention", display_output(result.get("message", "")) or "已有报告的校园计分仍待确认。"


def inspection_message(result):
    version = result.get("version") or {}
    actual = version.get("name") or "暂未读到"
    if version.get("state") == "unverified":
        actual += "（自动操作待核验）"
    login = {"logged_in": "已登录", "logged_in_page": "已登录主页，账号未展示",
             "login_required": "需要登录", "logged_out": "需要登录", "running": "有跑步页面",
             "target_page": "位于目标设置页", "manual_verification": "等待本人确认协议或验证",
             "consent_required": "等待本人确认协议", "verification_required": "等待本人验证"}.get(
                 result.get("login_state"), "以当前页面检查结果为准")
    detail = display_output(result.get("message", ""))
    return f"版本：{actual}；账号：{login}。" + detail


def local_task_view(instance: Instance):
    """Restore local display only; never resume a process or change native locks."""
    saved = manager_tasks.inspect(instance)
    state = saved.get("state", "unknown")
    key = (saved.get("signature"), state)
    if saved.get("blocked"):
        return key, saved["message"]
    native_locks = tuple((instance.directory / name).exists() for name in
                         ("oneclick-run.lock", "campus-replay.lock", "login.lock"))
    if any(native_locks):
        return (key, native_locks), "检测到先前任务标记，归属和运行状态待确认；请检查对应窗口。"
    if state == "finished":
        if saved.get("kind") in {"run", "verify"}:
            arguments = dict(started=saved["started"], ended=saved["finished_at"],
                             returncode=saved["returncode"], previous_signature=saved.get("previous_signature"))
            if saved["kind"] == "run":
                _, message = task_result_message(instance, distance_m=saved.get("distance_m"), **arguments)
            else:
                _, message = verification_result_message(instance, **arguments)
            return key, "上次任务：" + message
        return key, saved["message"]
    if state != "none":
        return key, ("上次任务：" if state == "exited" else "") + saved["message"]
    path = instance.directory / "oneclick-last-result.json"
    signature = result_signature(path)
    if signature is None:
        return key, ""
    try:
        with path.open("rb") as stream:
            raw = stream.read(2097153)
        if len(raw) > 2097152 or hashlib.sha256(raw).hexdigest() != signature:
            raise ValueError()
        old = json.loads(raw.decode("utf-8-sig"))
        stamp = datetime.fromisoformat(old["finished_at"])
        if old.get("serial") != instance.serial or stamp.tzinfo is None or stamp.timestamp() > time.time() + 5:
            raise ValueError()
        label = {"completed": "报告标记为完成", "already_completed": "已有目标记录",
                 "report_generated_pending_verification": "报告已生成，计分待确认",
                 "needs_attention": "需要检查"}.get(old.get("state"))
        if label is None:
            raise ValueError()
        date = stamp.astimezone(SHANGHAI).strftime("%m-%d %H:%M")
        return (key, signature), f"本地历史（{date}）：{label}；本次未自动恢复任务。"
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return (key, signature), "本地历史记录尚未核验，请查看已有结果；未自动恢复任务。"


def tracked_command_context(instance: Instance, command: list[str]):
    kind, distance = "environment", None
    if "--verify-result-only" in command:
        kind = "verify"
    elif any(Path(value).name == "oneclick_run.py" for value in command):
        kind, distance = "run", 6000
        if "--distance-km" in command:
            try:
                distance = int(command[command.index("--distance-km") + 1]) * 1000
            except (ValueError, IndexError):
                raise ValueError("运行距离参数无效，未启动后台任务。") from None
    elif "--repair-only" in command:
        kind = "repair"
    result = "result-verification.json" if kind == "verify" else "oneclick-last-result.json"
    return kind, distance, result_signature(instance.directory / result) if kind in {"run", "verify"} else None


def publish_latest_output(path: Path, instance: Instance):
    """Keep the old latest-log entry while retaining every task's own file."""
    alias = instance.directory / "setup-cache" / "manager-task-output.log"
    temporary = alias.with_name(".latest-output-" + secrets.token_hex(16) + ".tmp")
    try:
        os.link(path, temporary)
        os.replace(temporary, alias)
    except OSError:
        pass
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _running_locks(instance: Instance) -> bool:
    return any((instance.directory / name).exists()
               for name in ("oneclick-run.lock", "campus-replay.lock"))


@contextmanager
def credential_edit_lock(instance: Instance):
    """Share the login helper's exclusive lock while editing local ciphertext."""
    lock = instance.directory / "login.lock"
    token = secrets.token_hex(16)
    identity = None
    written = False
    try:
        if _running_locks(instance):
            raise ValueError("该实例有运行任务，请结束后再修改登录设置。")
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            info = os.fstat(descriptor)
            identity = (info.st_dev, info.st_ino)
            with os.fdopen(descriptor, "w", encoding="ascii") as stream:
                descriptor = None
                json.dump({"pid": os.getpid(), "token": token}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            written = True
        finally:
            if descriptor is not None:
                os.close(descriptor)
        if _running_locks(instance):
            raise ValueError("该实例刚启动了运行任务，未修改登录设置。")
        yield token
    except FileExistsError:
        raise ValueError("该实例已有登录操作，请等待完成后再修改。") from None
    finally:
        if identity is not None:
            try:
                info = lock.lstat()
                same_file = (info.st_dev, info.st_ino) == identity
                own_token = (not written or
                             json.loads(lock.read_text(encoding="ascii")).get("token") == token)
                if same_file and own_token:
                    lock.unlink()
            except (OSError, ValueError, TypeError, AttributeError):
                pass


def configure_manager_style(root):
    """Use a quiet, consistent palette for this window and its account editor."""
    root.configure(background="#F4F6FA")
    root.option_add("*TCombobox*Listbox.font", ("Microsoft YaHei UI", 10))
    style = ttk.Style(root)
    if "clam" in style.theme_names():
        style.theme_use("clam")
    font = ("Microsoft YaHei UI", 10)
    style.configure("Manager.TFrame", background="#F4F6FA")
    style.configure("Surface.Manager.TFrame", background="#FFFFFF")
    style.configure("Line.Manager.TFrame", background="#E5EAF2")
    style.configure("Card.Manager.TFrame", background="#FFFFFF", borderwidth=1, relief="solid", bordercolor="#DDE5EF")
    style.configure("Alert.Manager.TFrame", background="#FFF5DF", borderwidth=1, relief="solid", bordercolor="#F2D39D")
    style.configure("AlertBody.Manager.TFrame", background="#FFF5DF")
    style.configure("Alert.Manager.TLabel", background="#FFF5DF", foreground="#805213", font=("Microsoft YaHei UI", 9))
    style.configure("AlertTitle.Manager.TLabel", background="#FFF5DF", foreground="#805213", font=("Microsoft YaHei UI", 10, "bold"))
    style.configure("Metric.Manager.TLabel", background="#FFFFFF", foreground="#1C2B43", font=("Microsoft YaHei UI", 18, "bold"))
    style.configure("Soft.Manager.TButton", background="#EDF3FF", foreground="#2854B6", bordercolor="#D4E1FB")
    style.map("Soft.Manager.TButton", background=[("active", "#DFE9FF"), ("disabled", "#F2F5FA")], foreground=[("disabled", "#A0AABA"), ("!disabled", "#2854B6")])
    style.configure("Manager.TLabel", background="#FFFFFF", foreground="#1C2B43", font=font)
    style.configure("Muted.Manager.TLabel", background="#FFFFFF", foreground="#69788E", font=("Microsoft YaHei UI", 9))
    style.configure("Heading.Manager.TLabel", background="#FFFFFF", foreground="#1C2B43", font=("Microsoft YaHei UI", 16, "bold"))
    style.configure("Section.Manager.TLabel", background="#FFFFFF", foreground="#263750", font=("Microsoft YaHei UI", 10, "bold"))
    style.configure("Title.Manager.TLabel", background="#F4F6FA", foreground="#14233B", font=("Microsoft YaHei UI", 20, "bold"))
    style.configure("Caption.Manager.TLabel", background="#F4F6FA", foreground="#69788E", font=("Microsoft YaHei UI", 9))
    style.configure("Manager.TButton", font=font, padding=(12, 8), background="#FFFFFF", foreground="#33445E", bordercolor="#DCE3ED", lightcolor="#FFFFFF", darkcolor="#FFFFFF")
    style.map("Manager.TButton", background=[("disabled", "#F4F6FA"), ("active", "#EEF3FA")], foreground=[("disabled", "#A0AABA")])
    style.configure("Primary.Manager.TButton", background="#285EEA", foreground="#FFFFFF", bordercolor="#285EEA", font=("Microsoft YaHei UI", 10, "bold"), padding=(18, 10))
    style.map("Primary.Manager.TButton", background=[("disabled", "#DCE5F7"), ("active", "#1D4ED8")], foreground=[("disabled", "#8C9CB8"), ("!disabled", "#FFFFFF")], bordercolor=[("disabled", "#DCE5F7"), ("!disabled", "#285EEA")])
    style.configure("Danger.Manager.TButton", background="#FFF0F0", foreground="#AF3939", bordercolor="#F3CFCF")
    style.map("Danger.Manager.TButton", background=[("active", "#FFE1E1"), ("!active", "#FFF0F0")], foreground=[("disabled", "#B9A5A5"), ("!disabled", "#AF3939")])
    style.configure("Link.Manager.TButton", background="#FFFFFF", foreground="#526680", borderwidth=0, padding=(6, 7))
    style.map("Link.Manager.TButton", background=[("active", "#F1F5FB")])
    style.configure("Nav.Manager.TButton", background="#FFFFFF", foreground="#5C6F88", borderwidth=1, font=("Microsoft YaHei UI", 10), padding=(14, 12), anchor="w", justify="left")
    style.map("Nav.Manager.TButton", background=[("active", "#E8EEF8")])
    style.configure("Selected.Nav.Manager.TButton", background="#E5EDFF", foreground="#234FB8", borderwidth=1, bordercolor="#CAD9FC")
    style.map("Selected.Nav.Manager.TButton", background=[("active", "#DCE7FF"), ("!active", "#E5EDFF")])
    style.configure("Manager.TEntry", font=font, padding=(9, 7), fieldbackground="#FFFFFF", bordercolor="#D5DEEA")
    style.configure("Manager.TCombobox", font=font, padding=(9, 7), fieldbackground="#FFFFFF", background="#FFFFFF", bordercolor="#D5DEEA", arrowsize=13)
    style.map("Manager.TCombobox", fieldbackground=[("readonly", "#FFFFFF"), ("disabled", "#F2F4F8")], foreground=[("disabled", "#99A4B5"), ("!disabled", "#263750")])
    for name, background, foreground, border in (
        ("Green", "#E8F6ED", "#247047", "#CAE7D4"),
        ("Blue", "#EDF3FF", "#2F5EB7", "#D0DDF5"),
        ("Amber", "#FFF4DD", "#8A5D18", "#EED19F"),
        ("Gray", "#EFF2F6", "#69788E", "#DFE5ED"),
    ):
        style.configure(name + ".Badge.Manager.TLabel", background=background, foreground=foreground,
                        font=("Microsoft YaHei UI", 9, "bold"), padding=(9, 4))
        style.configure(name + ".Metric.Manager.TLabel", background="#FFFFFF", foreground=foreground,
                        font=("Microsoft YaHei UI", 18, "bold"))
        style.configure(name + ".Nav.Manager.TButton", background=background, foreground=foreground,
                        borderwidth=1, bordercolor=border)
        style.map(name + ".Nav.Manager.TButton", background=[("active", background)])
        style.configure("Selected." + name + ".Nav.Manager.TButton", background=background,
                        foreground=foreground, borderwidth=2, bordercolor="#5D83DE")
        style.map("Selected." + name + ".Nav.Manager.TButton", background=[("active", background), ("!active", background)])
    style.configure("Manager.Horizontal.TProgressbar", troughcolor="#E9EEF6", background="#3F79E3",
                    borderwidth=0, thickness=8)


def card_surface(parent, padding=(20, 16), *, fill="#FFFFFF", outline="#DDE5EF",
                 inner_style="Surface.Manager.TFrame"):
    """A native rounded surface; its contents still use ordinary Tk controls."""
    outer = tk.Canvas(parent, width=1, height=64, background="#F4F6FA",
                      highlightthickness=0, borderwidth=0)
    inner = ttk.Frame(outer, style=inner_style)
    padx, pady = padding
    window = outer.create_window((padx, pady), window=inner, anchor="nw")

    def draw(event):
        width, height = max(1, event.width), max(1, event.height)
        outer.itemconfigure(window, width=max(1, width - padx * 2))
        radius = min(14, width / 2, height / 2)
        points = (radius, 1, width - radius, 1, width - 1, 1, width - 1, radius,
                  width - 1, height - radius, width - 1, height - 1,
                  width - radius, height - 1, radius, height - 1, 1, height - 1,
                  1, height - radius, 1, radius, 1, 1)
        outer.delete("card_surface")
        outer.create_polygon(points, smooth=True, splinesteps=24, fill=fill, outline=outline,
                             width=1, tags="card_surface")
        outer.tag_lower("card_surface")

    def fit(_event):
        requested = inner.winfo_reqheight() + pady * 2
        if outer.winfo_reqheight() != requested:
            outer.configure(height=requested)

    outer.bind("<Configure>", draw)
    outer.bind("<Map>", lambda _event: outer.after(0, lambda: fit(None)))
    inner.bind("<Configure>", fit)
    return outer, inner


class Manager:
    def __init__(self, root: tk.Tk, instances: list[Instance]):
        self.root, self.instances = root, instances
        self.events = queue.Queue()
        self.rows = {}
        self.launch_lock = threading.Lock()
        self.workers = {}
        self.access_workers = {}
        self.recovery_workers = {}
        self.credential_dialogs = {}
        self.credential_closers = {}
        self.plan_dialog = None
        self.closing = threading.Event()
        self.health_worker = None
        self.health_started_monotonic = time.monotonic()
        self.diagnostic_worker = None
        self.task_views_checked_monotonic = 0.0
        self.shared_account_library = any(credential_store.shared_library_enabled(item.directory) for item in instances)
        configure_manager_style(root)
        self.selected_instance_id = None
        root.title("阳光跑多台管理")
        screen_width, screen_height = root.winfo_screenwidth(), root.winfo_screenheight()
        window_width = min(1160, max(760, screen_width - 80))
        window_height = min(830, max(420, screen_height - 110))
        root.geometry(f"{window_width}x{window_height}")
        root.minsize(min(900, window_width), min(600, window_height))
        root.protocol("WM_DELETE_WINDOW", self.close)

        header = ttk.Frame(root, padding=(24, 18, 24, 14), style="Manager.TFrame")
        header.pack(fill="x")
        ttk.Label(header, text="阳光跑", style="Title.Manager.TLabel").pack(side="left")
        ttk.Label(header, text="多台管理  /  " + str(len(instances)) + " 台模拟器",
                  style="Caption.Manager.TLabel").pack(side="left", padx=(16, 0), pady=(8, 0))
        ttk.Button(header, text="使用说明", style="Manager.TButton",
                   command=self.open_guide).pack(side="right")
        self.plan_button = ttk.Button(header, text="自动计划", style="Soft.Manager.TButton",
                                      command=self.open_automation_plan)
        self.plan_button.pack(side="right", padx=(0, 10))
        self.health_refresh_button = ttk.Button(header, text="检查全部连接", style="Soft.Manager.TButton",
                                                command=self.request_health_check)
        self.health_refresh_button.pack(side="right", padx=(0, 10))
        self.dashboard_counts = {name: 0 for name in ("connected", "working", "attention", "offline", "unknown")}
        self.dashboard_metric_values = {}
        overview = ttk.Frame(root, padding=(24, 0, 24, 12), style="Manager.TFrame")
        overview.pack(fill="x")
        for column, (key, title, tone) in enumerate((
            ("connected", "已连接", "Green"), ("working", "操作中", "Blue"),
            ("attention", "需处理", "Amber"), ("offline", "未连接", "Gray"), ("unknown", "待检查", "Gray"),
        )):
            overview.columnconfigure(column, weight=1, uniform="metrics")
            metric_surface, metric = card_surface(overview, padding=(14, 8))
            metric_surface.grid(row=0, column=column, sticky="ew", padx=(0, 10 if column < 4 else 0))
            value = tk.StringVar(value="0")
            self.dashboard_metric_values[key] = value
            ttk.Label(metric, text=title, style="Muted.Manager.TLabel").pack(side="left")
            ttk.Label(metric, textvariable=value, style=tone + ".Metric.Manager.TLabel").pack(side="right")
        ttk.Label(overview, text="连接状态与任务状态分别统计；“操作中”包含准备、登录和核验。",
                  style="Caption.Manager.TLabel").grid(row=1, column=0, columnspan=5, sticky="w", pady=(6, 0))

        footer = ttk.Frame(root, padding=(24, 8, 24, 12), style="Manager.TFrame")
        footer.pack(side="bottom", fill="x")
        self.diagnostic_status = tk.StringVar(value="账号、距离和配速按台选择；已启动的任务在关闭窗口后继续。")
        ttk.Label(footer, textvariable=self.diagnostic_status,
                  style="Caption.Manager.TLabel", wraplength=950).pack(anchor="w")

        workspace = ttk.Frame(root, padding=(16, 0, 20, 0), style="Manager.TFrame")
        workspace.pack(fill="both", expand=True)
        workspace.columnconfigure(1, weight=1)
        workspace.rowconfigure(0, weight=1)
        sidebar = ttk.Frame(workspace, style="Manager.TFrame")
        sidebar.grid(row=0, column=0, sticky="ns", padx=(0, 16))
        ttk.Label(sidebar, text="模拟器", style="Caption.Manager.TLabel").pack(anchor="w", padx=12, pady=(4, 10))
        self.device_search = tk.StringVar()
        self.device_filter = tk.StringVar(value="全部")
        search = ttk.Entry(sidebar, textvariable=self.device_search, style="Manager.TEntry", width=20)
        search.pack(fill="x", padx=(0, 2), pady=(0, 6))
        ttk.Label(sidebar, text="搜索编号或账号备注", style="Caption.Manager.TLabel").pack(anchor="w", padx=4)
        filters = ttk.Frame(sidebar, style="Manager.TFrame")
        filters.pack(fill="x", pady=(6, 4))
        self.device_filter_buttons = {}
        for label in ("全部", "需处理", "已连接"):
            button = ttk.Button(filters, text=label, width=6, style="Link.Manager.TButton",
                                command=lambda value=label: self.set_device_filter(value))
            button.pack(side="left", padx=(0, 3))
            self.device_filter_buttons[label] = button
        self.device_list_text = tk.StringVar()
        ttk.Label(sidebar, textvariable=self.device_list_text, style="Caption.Manager.TLabel", wraplength=225).pack(anchor="w", padx=4, pady=(0, 6))
        side_view = ttk.Frame(sidebar, style="Manager.TFrame")
        side_view.pack(fill="both", expand=True)
        side_view.columnconfigure(0, weight=1)
        side_view.rowconfigure(0, weight=1)
        self.sidebar_canvas = tk.Canvas(side_view, width=232, background="#F4F6FA",
                                        highlightthickness=0, borderwidth=0, yscrollincrement=0)
        self.sidebar_canvas.grid(row=0, column=0, sticky="nsew")
        side_scroll = ttk.Scrollbar(side_view, orient="vertical", command=self.sidebar_canvas.yview)
        side_scroll.grid(row=0, column=1, sticky="ns")
        self.sidebar_canvas.configure(yscrollcommand=side_scroll.set)
        self.sidebar_body = ttk.Frame(self.sidebar_canvas, style="Manager.TFrame")
        self.sidebar_body.columnconfigure(0, weight=1)
        self.sidebar_window = self.sidebar_canvas.create_window((0, 0), window=self.sidebar_body, anchor="nw")
        self.sidebar_body.bind("<Configure>", lambda _event: self.sidebar_canvas.configure(
            scrollregion=self.sidebar_canvas.bbox("all")))
        self.sidebar_canvas.bind("<Configure>", self._resize_sidebar)

        detail_view = ttk.Frame(workspace, style="Manager.TFrame")
        detail_view.grid(row=0, column=1, sticky="nsew")
        detail_view.columnconfigure(0, weight=1)
        detail_view.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(detail_view, background="#F4F6FA", highlightthickness=0,
                                borderwidth=0, yscrollincrement=0)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        vertical = ttk.Scrollbar(detail_view, orient="vertical", command=self.canvas.yview)
        vertical.grid(row=0, column=1, sticky="ns")
        self.canvas.configure(yscrollcommand=vertical.set)
        self.detail_body = ttk.Frame(self.canvas, style="Manager.TFrame")
        self.detail_body.columnconfigure(0, weight=1)
        self.detail_window = self.canvas.create_window((0, 0), window=self.detail_body, anchor="nw")
        self.detail_body.bind("<Configure>", lambda _event: self.canvas.configure(
            scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self._resize_details)
        root.bind("<MouseWheel>", self.scroll_rows)

        for position, instance in enumerate(instances):
            panel = ttk.Frame(self.detail_body, padding=(0, 0, 2, 8), style="Manager.TFrame")
            panel.columnconfigure(0, weight=1)
            panel.grid(row=0, column=0, sticky="nsew")
            nav_text = tk.StringVar(value="模拟器 " + instance.identifier + "\n尚未检查\n空闲")
            nav_button = ttk.Button(self.sidebar_body, textvariable=nav_text, width=24,
                                    style="Nav.Manager.TButton",
                                    command=lambda identifier=instance.identifier: self.select_instance(identifier))
            nav_button.grid(row=position, column=0, sticky="ew", pady=(0, 9), padx=(0, 3))

            alert_panel, alert_body = card_surface(panel, padding=(16, 13), fill="#FFF5DF", outline="#F2D39D",
                                                   inner_style="AlertBody.Manager.TFrame")
            alert_body.columnconfigure(0, weight=1)
            alert_panel.grid(row=0, column=0, sticky="ew", pady=(0, 12))
            alert_title, alert_text = tk.StringVar(), tk.StringVar()
            ttk.Label(alert_body, textvariable=alert_title, style="AlertTitle.Manager.TLabel").grid(row=0, column=0, sticky="w")
            alert_label = ttk.Label(alert_body, textvariable=alert_text, style="Alert.Manager.TLabel", wraplength=450)
            alert_label.grid(row=1, column=0, sticky="w", pady=(5, 0))
            alert_action = ttk.Button(alert_body, text="打开／查看模拟器", style="Manager.TButton",
                                      command=lambda item=instance: self.open_instance(item))
            alert_action.grid(row=0, column=1, rowspan=2, sticky="ne", padx=(14, 0))
            alert_panel.grid_remove()

            device_surface, device_card = card_surface(panel)
            device_card.columnconfigure(0, weight=1)
            device_surface.grid(row=1, column=0, sticky="ew", pady=(0, 12))

            heading = ttk.Frame(device_card, style="Surface.Manager.TFrame")
            heading.grid(row=0, column=0, sticky="ew")
            ttk.Label(heading, text="模拟器 " + instance.identifier,
                      style="Heading.Manager.TLabel").pack(side="left")
            opened = ttk.Button(heading, text="打开模拟器", style="Manager.TButton",
                                command=lambda item=instance: self.open_instance(item))
            opened.pack(side="right")
            connection_badge = ttk.Label(heading, text="尚未检查", style="Gray.Badge.Manager.TLabel")
            connection_badge.pack(side="right", padx=(0, 10))
            ttk.Label(device_card, text=instance.serial + "  ·  设备与账号",
                      style="Muted.Manager.TLabel").grid(row=1, column=0, sticky="w", pady=(4, 12))

            account_box = ttk.Frame(device_card, style="Surface.Manager.TFrame")
            account_box.grid(row=2, column=0, sticky="ew")
            account_box.columnconfigure(0, weight=1)
            ttk.Label(account_box, text="登录账号", style="Section.Manager.TLabel").grid(row=0, column=0, sticky="w")
            account = ttk.Button(account_box, text="共享账号库" if self.shared_account_library else "账号设置",
                                 style="Link.Manager.TButton",
                                 command=lambda item=instance: self.account_settings(item))
            account.grid(row=0, column=1, sticky="e", pady=(0, 3))
            account_choice = tk.StringVar(value="请选择使用方式")
            selector = ttk.Combobox(account_box, textvariable=account_choice, state="readonly",
                                    style="Manager.TCombobox", width=24)
            selector.grid(row=1, column=0, sticky="ew", padx=(0, 10))
            selector.bind("<<ComboboxSelected>>", lambda _event, item=instance: self.select_target_account(item))
            login = ttk.Button(account_box, text="切换并登录", style="Manager.TButton",
                               command=lambda item=instance: self.launch(item, "login"))
            login.grid(row=1, column=1, sticky="ew")
            account_hint = tk.StringVar()
            hint_label = ttk.Label(account_box, textvariable=account_hint,
                                   style="Muted.Manager.TLabel", wraplength=600)
            hint_label.grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
            recovery = ttk.Button(device_card, text="检查并恢复操作", style="Soft.Manager.TButton",
                                  command=lambda item=instance: self.recover_instance(item))
            recovery.grid(row=3, column=0, sticky="w", pady=(12, 0))
            access_status = tk.StringVar(value="待处理时仍可打开窗口；恢复仅处理已确认退出的本机任务标记。")
            access_label = ttk.Label(device_card, textvariable=access_status,
                                     style="Muted.Manager.TLabel", wraplength=600)
            access_label.grid(row=4, column=0, sticky="w", pady=(7, 0))

            plan_surface, plan_box = card_surface(panel)
            plan_surface.grid(row=4, column=0, sticky="ew", pady=(0, 12))
            plan_box.columnconfigure(0, weight=1)
            plan_box.columnconfigure(1, weight=1)
            ttk.Label(plan_box, text="运动参数", style="Section.Manager.TLabel").grid(
                row=0, column=0, sticky="w", pady=(0, 10))
            save = ttk.Button(plan_box, text="保存设置", style="Link.Manager.TButton",
                              command=lambda item=instance: self.save_pace(item))
            save.grid(row=0, column=1, sticky="e", pady=(0, 4))
            shortcuts = ttk.Frame(plan_box, style="Surface.Manager.TFrame")
            shortcuts.grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 10))
            distance_shortcuts = []
            for meters in (3000, 5000, 6000):
                shortcut = ttk.Button(shortcuts, text=run_settings.format_distance(meters), style="Manager.TButton",
                                      command=lambda identifier=instance.identifier, value=meters: self.choose_distance(identifier, value))
                shortcut.pack(side="left", padx=(0, 7))
                distance_shortcuts.append(shortcut)
            settings_error = ""
            try:
                initial_settings = run_settings.load_settings(instance.directory)
                initial_pace = initial_settings["pace_text"]
                initial_distance = run_settings.format_distance(initial_settings["distance_m"])
            except (OSError, ValueError) as exc:
                initial_pace, initial_distance = "5:20", "6公里"
                settings_error = f"距离或配速读取失败，请重新保存：{exc}"
            pace = tk.StringVar(value=initial_pace)
            distance = tk.StringVar(value=initial_distance)
            estimate = tk.StringVar()
            ttk.Label(plan_box, text="目标距离", style="Muted.Manager.TLabel").grid(row=2, column=0, sticky="w")
            ttk.Label(plan_box, text="配速  分:秒 / 公里", style="Muted.Manager.TLabel").grid(row=2, column=1, sticky="w")
            distance_entry = ttk.Combobox(plan_box, textvariable=distance, state="readonly", width=12,
                                          style="Manager.TCombobox",
                                          values=[run_settings.format_distance(value) for value in run_settings.DISTANCE_CHOICES_M])
            distance_entry.grid(row=3, column=0, sticky="ew", padx=(0, 16), pady=(5, 0))
            distance_entry.bind("<<ComboboxSelected>>", lambda _event, item=instance: self.update_estimate(item))
            entry = ttk.Entry(plan_box, textvariable=pace, width=12, style="Manager.TEntry")
            entry.grid(row=3, column=1, sticky="ew", pady=(5, 0))
            ttk.Label(plan_box, textvariable=estimate, style="Muted.Manager.TLabel").grid(
                row=4, column=0, columnspan=2, sticky="w", pady=(8, 0))

            actions = ttk.Frame(plan_box, style="Surface.Manager.TFrame")
            actions.grid(row=5, column=0, columnspan=2, sticky="w", pady=(16, 0))
            run = ttk.Button(actions, text="一键6公里", style="Soft.Manager.TButton",
                             command=lambda item=instance: self.launch(item, "run"))
            run.grid(row=0, column=1, sticky="w", padx=(8, 14))
            primary_text = tk.StringVar(value="按当前设置开始")
            run_selected = ttk.Button(actions, text="按当前设置开始", style="Primary.Manager.TButton",
                                      command=lambda item=instance: self.launch(item, "run_selected"))
            run_selected.grid(row=0, column=0, sticky="w")
            stop = ttk.Button(actions, text="暂停任务", style="Danger.Manager.TButton",
                              command=lambda item=instance: self.stop(item))
            stop.grid(row=0, column=2, sticky="w")
            resume = ttk.Button(actions, text="继续任务", style="Soft.Manager.TButton",
                                command=lambda item=instance: self.resume(item))
            resume.grid(row=0, column=3, sticky="w", padx=(8, 0))

            task_view_key, task_message = local_task_view(instance)
            status = tk.StringVar(value=settings_error or task_message or "空闲")
            status_surface, status_box = card_surface(panel)
            status_surface.grid(row=7, column=0, sticky="ew")
            task_heading = ttk.Frame(status_box, style="Surface.Manager.TFrame")
            task_heading.pack(fill="x")
            ttk.Label(task_heading, text="实时任务监控", style="Section.Manager.TLabel").pack(side="left")
            task_badge = ttk.Label(task_heading, text="空闲", style="Gray.Badge.Manager.TLabel")
            task_badge.pack(side="right")
            progress_bar = ttk.Progressbar(status_box, mode="determinate", maximum=100, value=0,
                                           style="Manager.Horizontal.TProgressbar")
            progress_bar.pack(fill="x", pady=(14, 6))
            progress_text = tk.StringVar(value="暂无本次应用里程采样")
            ttk.Label(status_box, textvariable=progress_text, style="Muted.Manager.TLabel").pack(anchor="w")
            elapsed_text = tk.StringVar(value="任务耗时 —")
            ttk.Label(status_box, textvariable=elapsed_text, style="Muted.Manager.TLabel").pack(anchor="w", pady=(4, 0))
            status_label = ttk.Label(status_box, textvariable=status, style="Manager.TLabel", wraplength=600)
            status_label.pack(anchor="w", pady=(7, 0))
            health = tk.StringVar(value="连接：尚未检查")
            health_label = ttk.Label(status_box, textvariable=health, style="Muted.Manager.TLabel", wraplength=600)
            health_label.pack(anchor="w", pady=(6, 0))

            more_button = ttk.Button(panel, text="更多操作  +", style="Manager.TButton",
                                     command=lambda identifier=instance.identifier: self.toggle_more(identifier))
            more_button.grid(row=8, column=0, sticky="w", pady=(14, 0))
            more_panel = ttk.Frame(panel, padding=(16, 12), style="Card.Manager.TFrame")
            more_panel.grid(row=9, column=0, sticky="ew", pady=(8, 0))
            repair = ttk.Button(more_panel, text="检查并修复", style="Manager.TButton",
                                command=lambda item=instance: self.launch(item, "repair"))
            inspect = ttk.Button(more_panel, text="检查状态", style="Manager.TButton",
                                 command=lambda item=instance: self.launch(item, "inspect"))
            verify = ttk.Button(more_panel, text="重新核验结果", style="Manager.TButton",
                                command=lambda item=instance: self.launch(item, "verify"))
            inspect.grid(row=0, column=0, sticky="w", padx=(0, 8))
            repair.grid(row=0, column=1, sticky="w", padx=(0, 8))
            verify.grid(row=0, column=2, sticky="w")
            more_note = ttk.Label(more_panel, text="检查状态只读；修复检查连接与定位；核验检查已有记录。",
                                  style="Muted.Manager.TLabel", wraplength=600)
            more_note.grid(row=1, column=0, columnspan=3, sticky="w", pady=(8, 0))
            more_panel.grid_remove()
            self.rows[instance.identifier] = {
                "status": status, "open": opened, "run": run, "busy": False,
                "pace": pace, "entry": entry, "save": save, "estimate": estimate,
                "distance": distance, "distance_entry": distance_entry, "run_selected": run_selected,
                "repair": repair, "inspect": inspect, "verify": verify, "health": health,
                "account": account, "login": login, "selector": selector, "account_choice": account_choice,
                "accounts": [], "selected_account": None, "current_account": None,
                "task_view_key": task_view_key, "account_display": "请选择使用方式",
                "panel": panel, "more_panel": more_panel, "more_button": more_button, "more_open": False,
                "nav_button": nav_button, "nav_text": nav_text, "stop": stop, "resume": resume,
                "account_hint": account_hint, "wrap_labels": [hint_label, access_label, status_label, health_label, more_note],
                "recovery": recovery, "access_status": access_status,
                "alert_label": alert_label, "alert_panel": alert_panel, "alert_text": alert_text, "alert_title": alert_title,
                "alert_action": alert_action, "connection_badge": connection_badge, "task_badge": task_badge,
                "progress_bar": progress_bar, "progress_text": progress_text, "elapsed_text": elapsed_text,
                "primary_text": primary_text, "distance_shortcuts": distance_shortcuts,
                "event_kind": None, "active_operation": None, "active_target_m": None, "paused": False,
                "last_observed_km": None, "observed_target_m": None, "sampled_monotonic": None,
                "operation_started_monotonic": None, "operation_finished_monotonic": None,
            }
            self.refresh_accounts(instance)
            pace.trace_add("write", lambda *_args, item=instance: self.update_estimate(item))
            distance.trace_add("write", lambda *_args, item=instance: self.update_estimate(item))
            self.update_estimate(instance)
            panel.grid_remove()

        diagnostics = ttk.Frame(sidebar, padding=(4, 10, 0, 4), style="Manager.TFrame")
        diagnostics.pack(fill="x")
        self.diagnostic_button = ttk.Button(diagnostics, text="导出诊断", style="Manager.TButton", command=self.export_diagnostics)
        self.diagnostic_button.pack(fill="x")
        ttk.Button(diagnostics, text="打开诊断目录", style="Link.Manager.TButton",
                   command=self.open_diagnostics).pack(fill="x", pady=(4, 0))
        self.select_instance(instances[0].identifier)
        self.device_search.trace_add("write", lambda *_args: self.filter_instances())
        root.after(100, self.poll)
        root.after(1200, self.start_health_check)

    def _resize_details(self, event):
        width = max(420, event.width)
        self.canvas.itemconfigure(self.detail_window, width=width)
        for row in self.rows.values():
            for label in row["wrap_labels"]:
                label.configure(wraplength=max(330, width - 68))
            row["alert_label"].configure(wraplength=max(220, width - 200))

    def _resize_sidebar(self, event):
        self.sidebar_canvas.itemconfigure(self.sidebar_window, width=event.width)
        self.root.after(0, self._reveal_selected_navigation)

    def select_instance(self, identifier):
        """Change only the visible workspace; never save, select an account or launch."""
        if self.closing.is_set() or identifier not in self.rows:
            return
        if self.rows[identifier].get("nav_visible") is False:
            self.device_search.set("")
            self.device_filter.set("全部")
        for key, row in self.rows.items():
            if key == identifier:
                row["panel"].grid(row=0, column=0, sticky="nsew")
            else:
                row["panel"].grid_remove()
        self.selected_instance_id = identifier
        self.canvas.yview_moveto(0)
        self.refresh_navigation()
        self.root.update_idletasks()
        self._reveal_selected_navigation()

    def _reveal_selected_navigation(self):
        if self.closing.is_set() or self.selected_instance_id not in self.rows:
            return
        button = self.rows[self.selected_instance_id]["nav_button"]
        if self.rows[self.selected_instance_id].get("nav_visible") is False:
            return
        top = button.winfo_y()
        bottom = top + button.winfo_height()
        viewport_top = self.sidebar_canvas.canvasy(0)
        viewport_height = self.sidebar_canvas.winfo_height()
        content_height = max(1, self.sidebar_body.winfo_height())
        if top < viewport_top:
            self.sidebar_canvas.yview_moveto(top / content_height)
        elif bottom > viewport_top + viewport_height:
            self.sidebar_canvas.yview_moveto((bottom - viewport_height + 4) / content_height)

    def toggle_more(self, identifier):
        """Expanding maintenance controls is a display operation only."""
        if self.closing.is_set() or identifier not in self.rows:
            return
        row = self.rows[identifier]
        row["more_open"] = not row["more_open"]
        if row["more_open"]:
            row["more_panel"].grid(row=9, column=0, sticky="ew", pady=(8, 0))
        else:
            row["more_panel"].grid_remove()
        row["more_button"].configure(text="收起更多操作  −" if row["more_open"] else "更多操作  +")

    @staticmethod
    def _brief(value, limit):
        value = " ".join(str(value).split())
        return value if len(value) <= limit else value[:limit - 1] + "…"

    def refresh_navigation(self):
        self.refresh_dashboard()

    def set_device_filter(self, value):
        if not self.closing.is_set() and value in self.device_filter_buttons:
            self.device_filter.set(value)
            self.filter_instances()

    def filter_instances(self, states=None):
        """Filter visible navigation only; keep the selected workspace and targets."""
        if self.closing.is_set():
            return
        query = self.device_search.get().strip().casefold()
        category = self.device_filter.get()
        visible = 0
        for position, (identifier, row) in enumerate(self.rows.items()):
            state = states[identifier] if states is not None else dashboard_state(row)
            public_text = ("模拟器 " + identifier + " " + row["account_display"]).casefold()
            match = (not query or query in public_text)
            if category == "需处理":
                match = match and (state["alert"] or state["connection"] == "attention")
            elif category == "已连接":
                match = match and state["connection"] == "ok"
            visible += bool(match)
            if row.get("nav_visible") != bool(match):
                if match:
                    row["nav_button"].grid(row=position, column=0, sticky="ew", pady=(0, 9), padx=(0, 3))
                else:
                    row["nav_button"].grid_remove()
                row["nav_visible"] = bool(match)
        suffix = " · 无匹配项" if not visible else ""
        if self.selected_instance_id in self.rows and self.rows[self.selected_instance_id].get("nav_visible") is False:
            suffix += " · 当前详情保持"
        self.device_list_text.set(f"显示 {visible} / {len(self.rows)} 台" + suffix)
        for label, button in self.device_filter_buttons.items():
            button.configure(style="Soft.Manager.TButton" if label == category else "Link.Manager.TButton")

    def refresh_dashboard(self, now=None):
        """Refresh public presentation from memory; no device or file access."""
        now = time.monotonic() if now is None else now
        counts = {name: 0 for name in self.dashboard_counts}
        states = {}
        for identifier, row in self.rows.items():
            state = dashboard_state(row, now=now)
            states[identifier] = state
            counts["connected"] += state["connection"] == "ok"
            counts["offline"] += state["connection"] == "offline"
            counts["unknown"] += state["connection"] in {"unknown", "stale"}
            counts["working"] += state["task"] == "working"
            needs_attention = state["alert"] or state["connection"] == "attention"
            counts["attention"] += needs_attention
            connection_tone = {"ok": "Green", "attention": "Amber"}.get(state["connection"], "Gray")
            task_tone = "Amber" if state["alert"] else "Blue" if state["task"] == "working" else "Gray"
            row["connection_badge"].configure(text=state["connection_text"],
                                               style=connection_tone + ".Badge.Manager.TLabel")
            paused = row.get("paused") is True and state["task"] == "working"
            task_text = "已暂停" if paused else state["task_text"]
            row["task_badge"].configure(text=task_text, style=("Amber" if paused else task_tone) + ".Badge.Manager.TLabel")
            if needs_attention:
                title = ("上次任务待核对" if state["historical"] else "本机任务待核对"
                         if state["task_text"] == "状态待核对" else "本次任务需要处理"
                         if state["alert"] else "连接需要查看")
                row["alert_title"].set(title)
                detail = row["status"].get() if state["alert"] else row["health"].get()
                row["alert_text"].set(self._brief(detail, 180))
                row["alert_panel"].grid(row=0, column=0, sticky="ew", pady=(0, 12))
            else:
                row["alert_panel"].grid_remove()
                row["alert_text"].set("")
                row["alert_title"].set("")
            tone = "Amber" if needs_attention else "Blue" if state["task"] == "working" else connection_tone
            prefix = "Selected." if identifier == self.selected_instance_id else ""
            row["nav_button"].configure(style=prefix + tone + ".Nav.Manager.TButton")
            account = "当前登录账号" if row.get("current_account") else row.get("account_display", "账号待选择")
            row["nav_text"].set("模拟器 " + identifier + "  ·  " + state["connection_text"] + "\n" +
                                self._brief(account, 14) + "\n" + task_text + " · " +
                                self._brief(row["status"].get(), 8))

            value, target = row.get("last_observed_km"), row.get("observed_target_m")
            if type(value) in (int, float) and math.isfinite(value) and type(target) is int and target > 0:
                percent = max(0.0, min(100.0, value * 100000 / target))
                row["progress_bar"].configure(value=percent)
                sample_time = row.get("sampled_monotonic")
                outdated = (type(sample_time) not in (int, float) or not math.isfinite(sample_time)
                            or not 0 <= now - sample_time < 45)
                label = "上次应用采样" if outdated or not row["busy"] else "应用里程采样"
                row["progress_text"].set(f"{label}  {value:.2f} / {target / 1000:g} 公里 · {percent:.0f}%")
            else:
                row["progress_bar"].configure(value=0)
                row["progress_text"].set("暂无本次应用里程采样")
            started = row.get("operation_started_monotonic")
            ended = row.get("operation_finished_monotonic")
            end = ended if type(ended) in (int, float) else now
            if (type(started) in (int, float) and math.isfinite(started)
                    and type(end) in (int, float) and math.isfinite(end) and end >= started):
                seconds = int(end - started)
                row["elapsed_text"].set(f"任务耗时 {seconds // 60:02d}:{seconds % 60:02d}（含准备与核验）")
            else:
                row["elapsed_text"].set("任务耗时 —")
        self.dashboard_counts = counts
        self.filter_instances(states)
        for key, value in counts.items():
            self.dashboard_metric_values[key].set(str(value))
        checking = self.health_worker is not None and self.health_worker.is_alive()
        self.health_refresh_button.configure(text="正在检查连接…" if checking else "检查全部连接",
                                              state="disabled" if checking or self.closing.is_set() else "normal")

    def request_health_check(self):
        """Start one bounded, read-only pass; do not create another timer chain."""
        if self.closing.is_set() or (self.health_worker is not None and self.health_worker.is_alive()):
            return
        self.health_worker = threading.Thread(target=self.health_check, daemon=True)
        self.health_refresh_button.configure(text="正在检查连接…", state="disabled")
        self.health_worker.start()

    def choose_distance(self, identifier, distance_m):
        """A preset edits only this device's draft; saving/starting stays explicit."""
        if self.closing.is_set() or identifier not in self.rows:
            return
        row = self.rows[identifier]
        instance = next(item for item in self.instances if item.identifier == identifier)
        if row["busy"] or self.locked(instance) or type(distance_m) is not int or distance_m not in run_settings.DISTANCE_CHOICES_M:
            return
        row["distance"].set(run_settings.format_distance(distance_m))
        self.update_estimate(instance)

    def capture_progress(self, instance, message):
        """Accept only this active run's genuine application-distance event."""
        row = self.rows[instance.identifier]
        target = row.get("active_target_m")
        if (row.get("active_operation") not in {"run", "run_selected"} or not row["busy"]
                or type(target) is not int or target not in run_settings.DISTANCE_CHOICES_M
                or not isinstance(message, str) or len(message) > 2048):
            return False
        match = re.fullmatch(r"应用里程\s+(\d+(?:\.\d{1,3})?)/(\d+(?:\.\d{1,3})?)公里(?:[；;][^\r\n]*)?", message.strip())
        if match is None:
            return False
        value, observed_target = map(float, match.groups())
        if (not math.isfinite(value) or not math.isfinite(observed_target)
                or abs(observed_target * 1000 - target) > 0.01
                or not 0 <= value <= target / 1000 + 0.25
                or (row.get("last_observed_km") is not None and value < row["last_observed_km"])):
            return False
        row.update(last_observed_km=value, observed_target_m=target, sampled_monotonic=time.monotonic())
        return True

    def focus_instance(self, instance):
        """Bring forward an already existing verified window; never launch it."""
        if self.closing.is_set():
            return
        try:
            sdk_root = Path(find_adb(instance.directory)).parent.parent
            focused = focus_existing_emulator(instance, sdk_root)
        except (OSError, ValueError):
            focused = False
        self.diagnostic_status.set("已定位模拟器 " + instance.identifier + "；请本人查看当前页面。" if focused else
                                   "未能唯一定位模拟器 " + instance.identifier + " 的已有窗口，请从任务栏手动打开。")

    def open_instance(self, instance):
        """Open the device window independently of account and task operations."""
        if self.closing.is_set():
            return
        worker = self.access_workers.get(instance.identifier)
        if worker is not None and worker.is_alive():
            return
        row = self.rows[instance.identifier]
        row["access_status"].set("正在查找本台窗口；未启动时检查后打开模拟器……")
        row["open"].configure(state="disabled")
        row["alert_action"].configure(state="disabled")

        def access():
            try:
                result = emulator_window.open_emulator(
                    instance, cancelled=self.closing.is_set,
                    on_status=lambda message: self.events.put(("access", instance.identifier, message)))
                message = result["message"]
            except Exception:
                message = "模拟器窗口未能打开；请检查本台配置与电脑可用内存后重试。"
            self.events.put(("access", instance.identifier, message))

        worker = threading.Thread(target=access, daemon=False)
        self.access_workers[instance.identifier] = worker
        worker.start()

    def recover_instance(self, instance):
        """Explicitly recheck local ownership; never resume an application task."""
        if self.closing.is_set():
            return
        row = self.rows[instance.identifier]
        self.request_health_check()
        if row["busy"]:
            row["access_status"].set("本台操作仍在执行；可先打开模拟器查看，等待操作结束后再恢复。")
            return
        worker = self.recovery_workers.get(instance.identifier)
        if worker is not None and worker.is_alive():
            return
        row["access_status"].set("正在核对本机任务；仅归档已确认退出的标记，不重发任何操作……")
        row["recovery"].configure(state="disabled")

        def recover():
            try:
                result = manager_recovery.recover(instance)
            except Exception:
                result = {"state": "unknown", "message": "本机任务状态尚不能确认；原标记保留，可先打开模拟器查看。",
                          "changed_count": 0}
            self.events.put(("recovery", instance.identifier, result))

        worker = threading.Thread(target=recover, daemon=False)
        self.recovery_workers[instance.identifier] = worker
        worker.start()

    def start_health_check(self):
        if self.closing.is_set():
            return
        if self.health_worker is None or not self.health_worker.is_alive():
            self.health_worker = threading.Thread(target=self.health_check, daemon=True)
            self.health_worker.start()
        self.root.after(10000, self.start_health_check)

    def health_check(self):
        """Bounded independent target checks; no UI, login or VM startup."""
        if self.closing.is_set():
            return
        pending = queue.Queue()
        for instance in self.instances:
            pending.put(instance)

        def sample_targets():
            while not self.closing.is_set():
                try:
                    instance = pending.get_nowait()
                except queue.Empty:
                    return
                if self.closing.is_set():
                    return
                try:
                    adb = find_adb(instance.directory)
                    if self.closing.is_set():
                        return
                    snapshot = android_connection.probe(adb, instance.serial,
                                                        expected_avd=instance.avd_name, timeout=3)
                    if self.closing.is_set():
                        return
                    code = snapshot["code"]
                    if snapshot["ready"]:
                        message = "已连接"
                    elif code == "unauthorized":
                        message, code = "等待调试授权", "unauthorized"
                    elif (snapshot["state"] == "device" or code in {
                            "wrong_device", "adb_unavailable", "permission_denied",
                            "connection_timeout", "invalid_configuration"}):
                        message = snapshot["message"]
                    else:
                        port_open = instance_port_open(instance)
                        if self.closing.is_set():
                            return
                        if snapshot["state"] == "offline" or port_open:
                            message, code = "启动中／等待连接恢复", "reconnecting"
                        else:
                            message, code = "未启动或尚未连接", "not_connected"
                except (OSError, ValueError, subprocess.SubprocessError, android_connection.ConnectionError):
                    message, code = "本台状态暂未读到，稍后重新检查", "probe_failed"
                if self.closing.is_set():
                    return
                checked = datetime.now(SHANGHAI).isoformat(timespec="seconds")
                checked_monotonic = time.monotonic()
                self.events.put(("health", instance.identifier, f"连接：{message} · {checked[11:19]}"))
                self.events.put(("health_sample", instance.identifier,
                                 {"checked_monotonic": checked_monotonic, "code": code}))
                try:
                    path = instance.directory / "setup-cache/device-health.json"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    temporary = path.with_suffix(".tmp")
                    temporary.write_text(json.dumps({"serial": instance.serial, "checked_at": checked,
                                                     "code": code, "message": message}, ensure_ascii=False),
                                         encoding="utf-8")
                    temporary.replace(path)
                except OSError:
                    pass

        # Daemon workers cannot keep the manager alive on close. Each probe has
        # its own short deadline; cancellation prevents another queued target.
        workers = []
        for _ in range(min(2, len(self.instances))):
            if self.closing.is_set():
                break
            worker = threading.Thread(target=sample_targets, daemon=True)
            workers.append(worker)
            worker.start()
        for worker in workers:
            while worker.is_alive():
                if self.closing.is_set():
                    return
                worker.join(0.1)

    def scroll_rows(self, event):
        if event.delta:
            widget = getattr(event, "widget", None)
            over_sidebar = False
            while widget is not None:
                if widget is self.sidebar_canvas:
                    over_sidebar = True
                    break
                widget = getattr(widget, "master", None)
            target = self.sidebar_canvas if over_sidebar else self.canvas
            target.yview_scroll(-1 if event.delta > 0 else 1, "units")

    @staticmethod
    def locked(instance: Instance) -> bool:
        return (_running_locks(instance) or (instance.directory / "login.lock").exists()
                or manager_tasks.inspect(instance)["blocked"])

    def refresh_accounts(self, instance: Instance):
        """Render public local labels only; never ask for login secrets."""
        row = self.rows[instance.identifier]
        try:
            accounts = credential_store.list_accounts(instance.directory)
            use_current = credential_store.is_current_account(instance.directory)
            labels = [item["label"] for item in accounts]
            # An index keeps equal user-provided labels distinguishable without
            # exposing their login names or opaque credential identifiers.
            displays = [CURRENT_ACCOUNT_LABEL] + [f"{position + 1}. {label}" for position, label in enumerate(labels)]
            selected = next((position for position, item in enumerate(accounts) if item["selected"]), None)
            row["accounts"] = accounts
            row["current_account"] = use_current
            row["selected_account"] = accounts[selected]["id"] if selected is not None and not use_current else None
            row["account_display"] = (CURRENT_ACCOUNT_LABEL if use_current else
                                      displays[selected + 1] if selected is not None else "请选择使用方式")
            row["selector"].configure(values=displays)
            row["account_choice"].set(row["account_display"])
            row["login"].configure(text="检查当前账号" if use_current else "切换并登录")
            row["account_hint"].set("保留此模拟器当前会话；登录失效时在模拟器内处理。" if use_current else
                                    "目标已选好；点击“切换并登录”才会操作应用。")
            return True
        except (credential_store.CredentialStoreError, OSError, ValueError, KeyError, TypeError):
            row["accounts"] = []
            row["selected_account"] = None
            row["current_account"] = None
            row["account_display"] = "账号读取失败"
            row["selector"].configure(values=[])
            row["account_choice"].set(row["account_display"])
            row["status"].set("账号资料不可用，请通过账号设置检查或重新保存")
            return False

    def select_target_account(self, instance: Instance):
        row = self.rows[instance.identifier]
        position = row["selector"].current()
        # A selection event has temporarily changed the Tk text; restore the
        # committed target before doing any lock/storage work.
        row["account_choice"].set(row["account_display"])
        if self.closing.is_set() or row["busy"] or not 0 <= position <= len(row["accounts"]):
            return
        try:
            with credential_edit_lock(instance) as token:
                shared_options = ({"edit_lock_token": token}
                                  if credential_store.shared_library_enabled(instance.directory) else {})
                if position == 0:
                    credential_store.use_current_account(instance.directory, **shared_options)
                else:
                    credential_store.select_account(instance.directory, row["accounts"][position - 1]["id"], **shared_options)
            if self.refresh_accounts(instance):
                row["status"].set("使用当前登录账号；不退出或切换，登录失效时请本人登录" if position == 0 else
                                  "目标账号已保存；点“切换并登录”后核对应用")
        except (credential_store.CredentialStoreError, OSError, ValueError):
            row["status"].set("目标账号未修改，请等待登录或运行结束后重试")

    def account_settings(self, instance: Instance):
        row = self.rows[instance.identifier]
        if self.closing.is_set() or row["busy"] or self.locked(instance):
            row["status"].set("请等待本实例的启动、登录或运行操作结束")
            return
        try:
            shared = credential_store.shared_library_enabled(instance.directory)
        except credential_store.CredentialStoreError:
            row["status"].set("共享账号库暂不可用，请保留现有文件并检查；未修改账号或登录。")
            return
        existing = (next((dialog for dialog in self.credential_dialogs.values() if dialog.winfo_exists()), None)
                    if shared else self.credential_dialogs.get(instance.identifier))
        if existing is not None and existing.winfo_exists():
            existing.lift()
            return
        dialog = tk.Toplevel(self.root)
        self.credential_dialogs[instance.identifier] = dialog
        dialog.title("共享账号库 · 账号设置" if shared else "模拟器" + instance.identifier + " · 账号设置")
        dialog.geometry("650x560")
        dialog.resizable(False, False)
        dialog.transient(self.root)
        box = ttk.Frame(dialog, padding=(26, 24), style="Surface.Manager.TFrame")
        box.pack(fill="both", expand=True)
        box.columnconfigure(1, weight=1)
        ttk.Label(box, text="共享账号库" if shared else "账号资料", style="Heading.Manager.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w")
        saved = tk.StringVar()
        ttk.Label(box, textvariable=saved, wraplength=590, style="Muted.Manager.TLabel").grid(row=1, column=0, columnspan=2, sticky="w", pady=(8, 22))
        listed, label, username, password = tk.StringVar(), tk.StringVar(), tk.StringVar(), tk.StringVar()
        sports_number = tk.StringVar(value="请选择已保存账号")
        ttk.Label(box, text="已保存账号", style="Manager.TLabel").grid(row=2, column=0, sticky="w", padx=(0, 18))
        selector = ttk.Combobox(box, textvariable=listed, state="readonly", width=38, style="Manager.TCombobox")
        selector.grid(row=2, column=1, sticky="ew", pady=(0, 16))
        ttk.Label(box, text="所选运动号", style="Manager.TLabel").grid(row=3, column=0, sticky="w")
        ttk.Label(box, textvariable=sports_number, style="Manager.TLabel").grid(
            row=3, column=1, sticky="w", pady=(0, 12))
        ttk.Label(box, text="备注名称", style="Manager.TLabel").grid(row=4, column=0, sticky="w")
        label_entry = ttk.Entry(box, textvariable=label, width=38, style="Manager.TEntry")
        label_entry.grid(row=4, column=1, sticky="ew", pady=6)
        ttk.Label(box, text="运动号", style="Manager.TLabel").grid(row=5, column=0, sticky="w")
        ttk.Entry(box, textvariable=username, width=38, style="Manager.TEntry").grid(row=5, column=1, sticky="ew", pady=6)
        ttk.Label(box, text="密码", style="Manager.TLabel").grid(row=6, column=0, sticky="w")
        ttk.Entry(box, textvariable=password, show="●", width=38, style="Manager.TEntry").grid(row=6, column=1, sticky="ew", pady=6)
        ttk.Label(box, text=("选择账号后，上方显示已保存的运动号；下方用于新增或更新资料，密码不回填。\n保存资料不会切换任何模拟器。\n被某台选用的资料需先改选，才能删除；正在使用时不能修改。" if shared else
                           "选择账号后，上方显示已保存的运动号；更新资料需在下方重新填写三项。\n新增只保存资料，不改变当前使用方式；密码不回填。\n删除只移除本机保存资料，不退出应用。"), wraplength=590, style="Muted.Manager.TLabel").grid(
            row=7, column=0, columnspan=2, sticky="w", pady=(18, 22))
        dialog_accounts = []

        def refresh_dialog(preferred_id=None):
            nonlocal dialog_accounts
            try:
                dialog_accounts = credential_store.list_accounts(instance.directory)
                selector.configure(values=[f"{index + 1}. {item['label']}" for index, item in enumerate(dialog_accounts)])
                selected = next((index for index, item in enumerate(dialog_accounts)
                                 if item["id"] == preferred_id), None)
                if selected is None:
                    selected = next((index for index, item in enumerate(dialog_accounts) if item["selected"]), None)
                if selected is None:
                    listed.set("未保存账号" if not dialog_accounts else "请选择要更新或删除的账号")
                else:
                    selector.current(selected)
                return show_sports_number()
            except (credential_store.CredentialStoreError, OSError, ValueError, KeyError, TypeError):
                dialog_accounts = []
                selector.configure(values=[])
                listed.set("账号读取失败")
                clear_inputs()
                saved.set("本机账号资料不可用，请保留现有文件并检查。")
                return False

        def clear_inputs(_event=None):
            sports_number.set("请选择已保存账号")
            label.set("")
            username.set("")
            password.set("")

        def show_sports_number(_event=None):
            clear_inputs()
            position = selector.current()
            if not 0 <= position < len(dialog_accounts):
                return True
            account_id = dialog_accounts[position]["id"]
            try:
                info = credential_store.get_account_info(instance.directory, account_id)
                if info["id"] != account_id or not isinstance(info["username"], str):
                    raise ValueError("Account details do not match the requested profile")
                sports_number.set(info["username"])
                return True
            except (credential_store.CredentialStoreError, OSError, ValueError, KeyError, TypeError):
                sports_number.set("暂时无法读取")
                saved.set("所选账号的运动号读取失败，请重新选择或关闭后再打开。")
                return False

        selector.bind("<<ComboboxSelected>>", show_sports_number)
        if refresh_dialog():
            saved.set("保存一次，各台均可选择。要登录到哪台，请回主窗口选中该模拟器。" if shared else
                      "当前使用应用内已登录账号；下方保存的账号仍可编辑，列表选择不会切换应用。" if row["current_account"] else
                      "选择列表可查看对应运动号，也可编辑资料；不会切换应用账号。")

        def close_dialog():
            clear_inputs()
            self.credential_dialogs.pop(instance.identifier, None)
            self.credential_closers.pop(instance.identifier, None)
            dialog.destroy()

        def update_credentials(operation):
            if self.closing.is_set() or row["busy"]:
                saved.set("本实例正在操作，请结束后再修改。")
                return
            try:
                position = selector.current()
                account_id = (dialog_accounts[position]["id"]
                              if 0 <= position < len(dialog_accounts) else None)
                if operation in {"update", "delete"} and account_id is None:
                    saved.set("请先在已保存账号列表中选择一项。")
                    return
                with credential_edit_lock(instance) as token:
                    shared_options = {"edit_lock_token": token} if shared else {}
                    if operation == "delete":
                        credential_store.delete_account(instance.directory, account_id, **shared_options)
                        account_id = None
                    else:
                        account_id = credential_store.save_account(
                            instance.directory, label.get(), username.get(), password.get(),
                            account_id=account_id if operation == "update" else None, **shared_options)
                clear_inputs()
                refresh_dialog(account_id)
                if shared:
                    self.refresh_shared_accounts()
                else:
                    self.refresh_accounts(instance)
                if operation == "delete":
                    saved.set("所选本机登录资料已删除；应用内登录未改变。")
                    row["status"].set("本机资料已删除；请核对目标账号")
                elif operation == "new":
                    saved.set("账号已加密保存，所有模拟器均可选择；各台原有选择保持。" if shared else
                              "新账号已加密保存，使用方式未改变；改用它需在主窗口选择后点“切换并登录”。")
                    row["status"].set("资料已保存；仍使用当前登录账号" if row["current_account"] else
                                      "资料已保存；当前目标未改变")
                else:
                    saved.set("共享资料已更新，各台选择与当前登录保持。" if shared else "所选账号资料已更新；应用内登录未改变。")
                    row["status"].set("账号资料已更新，使用方式未改变")
            except (credential_store.CredentialStoreError, OSError, ValueError):
                # No exception text, account value or password reaches a label.
                saved.set("未能修改：请检查填写内容；被选用的账号要先改选才能删除，正在登录或运行时不能修改共享资料。" if shared else
                          "未能修改：请检查填写内容，并确认本实例没有运行或登录任务。")

        controls = ttk.Frame(box, style="Surface.Manager.TFrame")
        controls.grid(row=8, column=0, columnspan=2, sticky="e")
        ttk.Button(controls, text="新增保存", style="Primary.Manager.TButton", command=lambda: update_credentials("new")).pack(side="left", padx=4)
        ttk.Button(controls, text="更新所选", style="Manager.TButton", command=lambda: update_credentials("update")).pack(side="left", padx=4)
        ttk.Button(controls, text="删除所选", style="Danger.Manager.TButton", command=lambda: update_credentials("delete")).pack(side="left", padx=4)
        ttk.Button(controls, text="关闭", style="Manager.TButton", command=close_dialog).pack(side="left", padx=4)
        dialog.protocol("WM_DELETE_WINDOW", close_dialog)
        self.credential_closers[instance.identifier] = close_dialog
        label_entry.focus_set()

    def refresh_shared_accounts(self):
        """Refresh public choices on every row without changing a target or session."""
        for instance in self.instances:
            row = self.rows[instance.identifier]
            status = row["status"].get()
            success = self.refresh_accounts(instance)
            if success or row["busy"]:
                row["status"].set(status)

    def update_estimate(self, instance: Instance):
        row = self.rows[instance.identifier]
        try:
            distance = run_settings.parse_distance(row["distance"].get())
            row["primary_text"].set("开始 " + run_settings.format_distance(distance))
            row["run_selected"].configure(text=row["primary_text"].get())
            for shortcut, meters in zip(row["distance_shortcuts"], (3000, 5000, 6000)):
                shortcut.configure(style="Soft.Manager.TButton" if meters == distance else "Manager.TButton")
            seconds = (distance // 1000) * run_settings.parse_pace(row["pace"].get())
            minutes, rest = divmod(seconds, 60)
            row["estimate"].set(f"{run_settings.format_distance(distance)}预计 {minutes}分{rest:02d}秒")
        except ValueError:
            row["primary_text"].set("按当前设置开始")
            row["run_selected"].configure(text=row["primary_text"].get())
            row["estimate"].set("请选择距离及有效配速")

    def save_pace(self, instance: Instance, announce=True, *, include_distance=True) -> bool:
        row = self.rows[instance.identifier]
        if row["busy"] or self.locked(instance):
            messagebox.showinfo("暂时不能修改", "该实例正在启动或运行，请结束后再改距离或配速。", parent=self.root)
            return False
        try:
            distance = run_settings.parse_distance(row["distance"].get()) if include_distance else None
            settings = run_settings.save_settings(instance.directory, row["pace"].get(), distance_m=distance)
            row["pace"].set(settings["pace_text"])
            if include_distance:
                row["distance"].set(run_settings.format_distance(settings["distance_m"]))
            self.update_estimate(instance)
            if announce:
                row["status"].set("本实例设置已保存：" + run_settings.format_distance(settings["distance_m"]) + "，" + settings["pace_text"])
            return True
        except (OSError, ValueError) as exc:
            messagebox.showerror("设置未保存", str(exc), parent=self.root)
            return False

    def launch(self, instance: Instance, operation: str):
        if operation == "open":
            self.open_instance(instance)
            return
        row = self.rows[instance.identifier]
        if self.closing.is_set() or row["busy"]:
            return
        if operation not in {"open", "run", "run_selected", "login", "repair", "inspect", "verify"}:
            row["status"].set("未识别的操作")
            return
        if self.locked(instance):
            row["status"].set("本实例已有登录或运行任务，请等待完成")
            return
        if operation not in {"repair", "inspect", "verify"}:
            previous_target = (row["current_account"], row["selected_account"])
            if not self.refresh_accounts(instance):
                return
            if previous_target != (row["current_account"], row["selected_account"]):
                row["status"].set("账号使用方式已在其他窗口改变，已刷新；请核对后重新点击")
                return
        distance_m = None
        if operation in {"run", "run_selected"}:
            if not self.save_pace(instance, announce=False, include_distance=(operation == "run_selected")):
                return
            distance_m = 6000 if operation == "run" else run_settings.parse_distance(row["distance"].get())
        filename = instance.directory / ("start_environment.py" if operation in {"open", "login", "repair"}
                                         else "login_helper.py" if operation == "inspect" else "oneclick_run.py")
        if not filename.is_file():
            messagebox.showerror("暂时无法打开", f"{instance.label} 缺少启动文件，请先完成该实例配置。\n{filename}", parent=self.root)
            return
        row["busy"] = True
        row.update(event_kind="status", active_operation=operation, active_target_m=distance_m,
                   operation_started_monotonic=time.monotonic(), operation_finished_monotonic=None,
                   last_observed_km=None, observed_target_m=None, sampled_monotonic=None, paused=False)
        row["run"].configure(state="disabled")
        row["run_selected"].configure(state="disabled")
        row["repair"].configure(state="disabled")
        row["inspect"].configure(state="disabled")
        row["verify"].configure(state="disabled")
        row["entry"].configure(state="disabled")
        row["distance_entry"].configure(state="disabled")
        row["save"].configure(state="disabled")
        row["account"].configure(state="disabled")
        row["login"].configure(state="disabled")
        row["selector"].configure(state="disabled")
        row["status"].set("正在检查设备与内存……")
        # A login worker must finish its lock cleanup even if the window closes.
        thread = threading.Thread(target=self.worker, args=(instance, operation, filename, distance_m),
                                  daemon=(operation in {"run", "run_selected", "repair", "verify"}))
        self.workers[instance.identifier] = thread
        thread.start()

    def logged_process(self, instance: Instance, command: list[str], environment: dict, *, timeout=None) -> dict:
        """Detach safely on close: inherited files remain valid in the child."""
        if self.closing.is_set():
            return {"state": "cancelled"}
        kind, distance, previous = tracked_command_context(instance, command)
        task = manager_tasks.begin(instance, kind=kind, distance_m=distance, previous_signature=previous)
        output_path, started = task.output_path, task.started
        try:
            with output_path.open("xb") as stream:
                if self.closing.is_set():
                    manager_tasks.abandon_before_spawn(task)
                    return {"state": "cancelled"}
                process = subprocess.Popen(command, cwd=str(instance.directory), env=environment,
                                           stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                                           creationflags=HIDDEN, shell=False)
        except Exception:
            manager_tasks.abandon_before_spawn(task)
            raise
        publish_latest_output(output_path, instance)
        try:
            manager_tasks.bind(task, process.pid)
        except manager_tasks.TaskStateError:
            returncode = process.poll()
            if type(returncode) is not int:
                raise manager_tasks.TaskStateError() from None
        offset, pending, latest, failure_reason, failure_priority = 0, b"", "", "", 0
        observed = time.monotonic()
        while True:
            returncode = process.poll()
            offset, pending, lines = read_task_output(output_path, offset, pending, final=returncode is not None)
            meaningful = [line for line in lines if not diagnostic_path_line(line)]
            for line in meaningful:
                if line.startswith(("任务已暂停：", "任务已继续：")):
                    self.events.put(("pause_state", instance.identifier, line))
                if line.startswith("应用里程 "):
                    self.events.put(("progress", instance.identifier, line))
                if re.search(r"启动未完成|需要处理|失败|超时|无法|未能|拒绝|不匹配|错误", line):
                    priority = 2 if line.startswith(("启动未完成：", "需要处理：")) else 1
                    if priority >= failure_priority:
                        failure_reason, failure_priority = line, priority
            if meaningful:
                latest = meaningful[-1]
                self.events.put(("status", instance.identifier, "需要处理：" + failure_text(failure_reason)
                                 if failure_priority == 2 else latest))
            if returncode is not None:
                manager_tasks.finish(task, returncode)
                return {"state": "finished", "started": started, "ended": time.time(),
                        "returncode": returncode, "last_output": failure_reason or latest,
                        "output_path": str(output_path)}
            if self.closing.is_set():
                return {"state": "detached", "started": started, "last_output": latest,
                        "output_path": str(output_path)}
            if timeout is not None and time.monotonic() - observed >= timeout:
                return {"state": "timeout", "started": started, "last_output": latest,
                        "output_path": str(output_path)}
            self.closing.wait(0.25)

    def worker(self, instance: Instance, operation: str, filename: Path, distance_m: int | None = None):
        try:
            environment = os.environ.copy()
            environment["PYTHONUTF8"] = "1"
            environment["PYTHONIOENCODING"] = "utf-8"
            if self.closing.is_set():
                self.events.put(("done", instance.identifier, "已取消后续操作；未启动新任务"))
                return
            if operation == "inspect":
                self.events.put(("status", instance.identifier, "正在只读检查连接、版本和当前页面……"))
                adb = find_adb(instance.directory)
                android_connection.wait_ready(adb, instance.serial, env=environment,
                                              expected_avd=instance.avd_name, timeout=20,
                                              cancelled=self.closing.is_set,
                                              on_status=lambda state: self.events.put(
                                                  ("status", instance.identifier, state["message"])))
                with credential_edit_lock(instance) as token:
                    result = login_helper.inspect_status(instance.directory, instance.serial, instance.avd_name,
                                                         cancelled=self.closing.is_set, lock_token=token)
                self.events.put(("done", instance.identifier, inspection_message(result)))
                return
            if operation == "verify":
                if self.locked(instance):
                    raise ValueError("本实例已有任务，请等待完成后再核验已有结果。")
                path = instance.directory / "result-verification.json"
                previous_signature = result_signature(path)
                self.events.put(("status", instance.identifier, "正在核验已有结果，不重新开始……"))
                result = self.logged_process(instance, [python_executable(), "-u", str(filename),
                                                        "--verify-result-only", "--observe-account"],
                                             environment, timeout=180)
                if result["state"] != "finished":
                    self.events.put(("attention", instance.identifier,
                                     "本次核验仍在后台或已停止监视，原记录保留；未开始跑步。"))
                    return
                kind, message = verification_result_message(instance, started=result["started"], ended=result["ended"],
                                                            returncode=result["returncode"],
                                                            previous_signature=previous_signature,
                                                            last_output=result["last_output"])
                self.events.put((kind, instance.identifier, message))
                return
            self.events.put(("status", instance.identifier, "等待启动检查，请稍候……"))
            # Serialize boot preparation across rows so simultaneous clicks do
            # not all approve themselves against the same free-memory reading.
            with self.launch_lock:
                if self.closing.is_set():
                    self.events.put(("done", instance.identifier, "已取消后续操作；未启动新任务"))
                    return
                if self.locked(instance):
                    raise ValueError("该实例已有登录或运行任务，请等待完成。")
                online = check_launch_capacity(instance, cancelled=self.closing.is_set,
                                               on_status=lambda state: self.events.put(
                                                   ("status", instance.identifier, state["message"])))
                if operation in {"open", "login", "repair"} or not online:
                    helper = instance.directory / "start_environment.py"
                    if not helper.is_file():
                        raise ValueError("该实例缺少环境启动文件，请先完成配置。")
                    self.events.put(("status", instance.identifier, "正在检查并修复环境……" if operation == "repair" else "正在打开对应模拟器……"))
                    flag = "--repair-only" if operation == "repair" else "--emulator-only"
                    result = self.logged_process(instance, [python_executable(), "-u", str(helper), flag], environment,
                                                 timeout=600 if operation == "repair" else 240)
                    if result["state"] != "finished":
                        message = ("检查或启动仍在后台进行，未执行后续登录或跑步；请查看本实例日志。"
                                   if result["state"] == "timeout" else "已取消后续操作；已启动的环境检查保留")
                        self.events.put(("attention" if result["state"] == "timeout" else "done", instance.identifier, message))
                        return
                    if result["returncode"]:
                        self.events.put(("attention", instance.identifier, "环境检查未完成：" +
                                         (failure_text(result["last_output"]) or "请查看本实例日志。")))
                        return
                    if operation == "repair":
                        self.events.put(("done", instance.identifier, "环境检查与修复完成；未登录或启动跑步。"))
                        return
            # Login deliberately happens outside the shared boot lock. Different
            # instances can therefore complete their own UI login concurrently.
            if self.closing.is_set():
                self.events.put(("done", instance.identifier, "已取消后续操作；模拟器保留"))
                return
            if operation in {"run", "run_selected"}:
                target = 6000 if operation == "run" else distance_m
                if type(target) is not int or target not in run_settings.DISTANCE_CHOICES_M:
                    raise ValueError("请选择支持的距离后再开始。")
                command = hidden_run_command(filename, distance_m=target)
                previous_signature = result_signature(instance.directory / "oneclick-last-result.json")
                self.events.put(("status", instance.identifier, "正在准备并运行，请查看本行进度……"))
                result = self.logged_process(instance, command, environment)
                if result["state"] != "finished":
                    self.events.put(("done", instance.identifier, "已停止管理器监视；已启动的任务继续运行。"))
                    return
                kind, message = task_result_message(instance, started=result["started"], ended=result["ended"],
                                                    returncode=result["returncode"], distance_m=target,
                                                    previous_signature=previous_signature,
                                                    last_output=result["last_output"])
                self.events.put((kind, instance.identifier, message))
                return
            else:
                if operation == "login" or credential_store.credentials_present(instance.directory):
                    self.events.put(("status", instance.identifier, "正在检查应用并进行一次自动登录……"))
                    result = login_helper.ensure_login(instance.directory, instance.serial, instance.avd_name,
                                                       cancelled=self.closing.is_set,
                                                       force_switch=(operation == "login"))
                    message = result.get("message") if isinstance(result, dict) else None
                    if not isinstance(message, str) or not message:
                        message = "自动登录未完成，请本人检查对应模拟器。"
                else:
                    message = "已打开；默认使用当前登录账号，登录失效时请本人在对应窗口登录"
            self.events.put(("done", instance.identifier, message))
        except credential_store.CredentialStoreError:
            self.events.put(("error", instance.identifier, "本机登录资料不可用，请通过账号设置重新保存或清除。"))
        except manager_tasks.TaskStateError as exc:
            self.events.put(("attention", instance.identifier, str(exc)))
        except android_connection.ConnectionError as exc:
            self.events.put(("attention", instance.identifier, str(exc)))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            self.events.put(("error", instance.identifier, str(exc)))
        except Exception:
            self.events.put(("error", instance.identifier, "操作未完成，请检查对应窗口后重试。"))

    def stop(self, instance: Instance):
        if self.closing.is_set():
            return
        row = self.rows[instance.identifier]
        lock = instance.directory / "oneclick-run.lock"
        if not lock.is_file():
            row["access_status"].set("未找到可暂停的一键任务标记；已有记录保持，可点“检查并恢复操作”核对。")
            return
        try:
            (instance.directory / "stop-oneclick-run.flag").write_text(
                "Requested from the selected instance manager at " + datetime.now().isoformat() + "\n", encoding="utf-8")
            row["access_status"].set("已请求暂停，等待原任务确认；显示“已暂停”后点“继续任务”，会保留同一条记录。")
        except OSError as exc:
            messagebox.showerror("未能请求停止", f"无法写入{instance.label}的停止标记。\n{exc}", parent=self.root)

    def resume(self, instance: Instance):
        """Request continuation of this exact paused worker, never launch a task."""
        if self.closing.is_set():
            return
        row = self.rows[instance.identifier]
        try:
            result = task_pause.request_resume(instance.directory, instance.serial)
            message = result["message"]
        except Exception:
            message = "尚未确认可继续的原任务；请保留现有记录并查看模拟器，不会新建或重新开始。"
        row["access_status"].set(message)

    def open_automation_plan(self):
        """Edit a draft only; opening never installs or runs a scheduled task."""
        if self.closing.is_set():
            return
        dialog = self.plan_dialog
        if dialog is not None and dialog.winfo_exists():
            dialog.lift()
            return
        try:
            from automation_plan_ui import open_plan_editor
            self.plan_dialog = open_plan_editor(
                self.root, BASE, self.instances,
                on_saved=lambda: self.diagnostic_status.set("自动计划草稿已保存；尚未启用定时、登录或运动。"))
        except Exception:
            self.diagnostic_status.set("自动计划设置暂时无法打开；已有账号、设置和任务保持。")

    def open_guide(self):
        try:
            if not GUIDE.is_file():
                raise OSError("未找到多台操作说明.md。")
            os.startfile(str(GUIDE))
        except OSError as exc:
            messagebox.showerror("无法打开说明", str(exc), parent=self.root)

    def export_diagnostics(self):
        if self.closing.is_set() or (self.diagnostic_worker is not None and self.diagnostic_worker.is_alive()):
            return
        self.diagnostic_button.configure(state="disabled")
        self.diagnostic_status.set("正在整理本地状态摘要……")
        self.diagnostic_worker = threading.Thread(target=self._export_diagnostics, daemon=True)
        self.diagnostic_worker.start()

    def _export_diagnostics(self):
        try:
            import diagnostics
            if self.closing.is_set():
                return
            path = diagnostics.export_diagnostics(self.instances, BASE / "setup-cache" / "diagnostics")
            if not self.closing.is_set():
                self.events.put(("diagnostic", "", "已导出：" + path.name + "；点“打开诊断目录”查看。"))
        except Exception:
            if not self.closing.is_set():
                self.events.put(("diagnostic", "", "诊断导出未完成，请检查工具目录是否可写后重试。"))

    def open_diagnostics(self):
        try:
            directory = BASE / "setup-cache" / "diagnostics"
            if not directory.is_dir():
                self.diagnostic_status.set("请先点“导出诊断”生成本地状态摘要。")
                return
            if directory.resolve() != directory or directory.is_symlink():
                raise OSError()
            os.startfile(str(directory))
        except (OSError, ValueError):
            self.diagnostic_status.set("诊断目录暂时无法打开，请重新导出后再试。")

    def refresh_health_age(self, now=None):
        now = time.monotonic() if now is None else now
        for row in self.rows.values():
            sampled = row.get("health_checked_monotonic", self.health_started_monotonic)
            if now - sampled >= HEALTH_STALE_SECONDS:
                row["health"].set("连接状态已过期，正在复查；请以新检查结果为准。")

    def refresh_task_views(self):
        now = time.monotonic()
        if now - self.task_views_checked_monotonic < 1:
            return
        self.task_views_checked_monotonic = now
        for instance in self.instances:
            row = self.rows[instance.identifier]
            if row["busy"]:
                continue
            key, message = local_task_view(instance)
            if key != row.get("task_view_key"):
                row["task_view_key"] = key
                if message:
                    row["status"].set(message)
            ticket = task_pause.inspect(instance.directory, instance.serial)
            was_paused = row.get("paused", False)
            row["paused"] = ticket is not None
            if ticket is not None:
                row["status"].set("任务已暂停：原任务仍在后台，点击“继续任务”接续同一条记录；应用可能仍在计时。")
            elif was_paused and row["status"].get().startswith("任务已暂停："):
                row["status"].set(message or "暂停状态已变化，请查看原任务；本窗口未自动开始或提交运动。")

    def close(self):
        if self.plan_dialog is not None and self.plan_dialog.winfo_exists():
            editor = getattr(self.plan_dialog, "plan_editor", None)
            if editor is not None and not editor.request_close():
                return
        self.closing.set()
        for closer in list(self.credential_closers.values()):
            closer()
        self.finish_close()

    def finish_close(self):
        waiting = any(worker.is_alive() and not worker.daemon
                      for group in (self.workers, self.access_workers, self.recovery_workers)
                      for worker in group.values())
        if waiting:
            for row in self.rows.values():
                if row["busy"]:
                    row["status"].set("正在等待登录操作安全结束……")
            self.root.after(100, self.finish_close)
        else:
            self.root.destroy()

    def poll(self):
        if self.closing.is_set():
            return
        while True:
            try:
                kind, identifier, message = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "diagnostic":
                self.diagnostic_status.set(message)
                self.diagnostic_button.configure(state="normal")
                continue
            row = self.rows[identifier]
            if kind == "pause_state":
                row["paused"] = message.startswith("任务已暂停：")
                row["status"].set(message)
                continue
            if kind == "access":
                row["access_status"].set(message)
                continue
            if kind == "recovery":
                row["access_status"].set(message["message"])
                instance = next(item for item in self.instances if item.identifier == identifier)
                key, restored = local_task_view(instance)
                row["task_view_key"] = key
                if message["state"] in {"recovered", "clear"} and not row["busy"]:
                    row["event_kind"] = None
                    row["status"].set(restored or "本机无活动任务；未启动新的操作。")
                continue
            if kind == "progress":
                instance = next(item for item in self.instances if item.identifier == identifier)
                self.capture_progress(instance, message)
                continue
            if kind == "health_sample":
                row["health_checked_monotonic"] = message["checked_monotonic"]
                row["health_code"] = message["code"]
                continue
            if kind == "health":
                row["health"].set(message)
                continue
            row["status"].set(message)
            if kind == "status":
                if message.startswith(("任务已暂停：", "任务已继续：")):
                    row["paused"] = message.startswith("任务已暂停：")
                instance = next(item for item in self.instances if item.identifier == identifier)
                self.capture_progress(instance, message)
            if kind in {"done", "error", "attention"}:
                row["event_kind"] = kind
                row["operation_finished_monotonic"] = time.monotonic()
                row["busy"] = False
                row["paused"] = False
                instance = next(item for item in self.instances if item.identifier == identifier)
                self.refresh_accounts(instance)
                # An unrelated account-list refresh must not erase a task result.
                row["status"].set(message)
                row["task_view_key"] = local_task_view(instance)[0]
            if kind == "error":
                messagebox.showerror("暂时无法继续", message, parent=self.root)
        self.refresh_health_age()
        self.refresh_task_views()
        for instance in self.instances:
            row = self.rows[instance.identifier]
            blocked = self.closing.is_set() or row["busy"] or self.locked(instance)
            for key in ("run", "run_selected", "repair", "inspect", "verify", "entry", "save", "account", "login"):
                row[key].configure(state="disabled" if blocked else "normal")
            access_worker = self.access_workers.get(instance.identifier)
            access_blocked = self.closing.is_set() or (access_worker is not None and access_worker.is_alive())
            for key in ("open", "alert_action"):
                row[key].configure(state="disabled" if access_blocked else "normal")
            row["resume"].configure(state="disabled" if self.closing.is_set() else "normal")
            recovery_worker = self.recovery_workers.get(instance.identifier)
            row["recovery"].configure(state="disabled" if self.closing.is_set() or
                                      (recovery_worker is not None and recovery_worker.is_alive()) else "normal")
            row["selector"].configure(state="disabled" if blocked else "readonly")
            row["distance_entry"].configure(state="disabled" if blocked else "readonly")
            for shortcut in row["distance_shortcuts"]:
                shortcut.configure(state="disabled" if blocked else "normal")
        self.refresh_navigation()
        self.root.after(100, self.poll)


def _manager_workspace_identity() -> str:
    return hashlib.sha256(os.path.normcase(str(BASE.resolve())).encode("utf-8")).hexdigest()[:32]


def register_manager_window(root) -> None:
    """Tag this workspace's actual top-level HWND, never a window found by title."""
    if os.name != "nt":
        return
    root.update_idletasks()
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    user.GetAncestor.restype = ctypes.c_void_p
    user.SetPropW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_void_p]
    user.SetPropW.restype = ctypes.c_int
    window = user.GetAncestor(root.winfo_id(), 2)  # GA_ROOT is Tk's wrapper HWND.
    property_name = "CodexReplayManagerWorkspace_" + _manager_workspace_identity()
    if not window or not user.SetPropW(window, property_name, 1):
        raise OSError("无法登记本目录的管理器窗口，请关闭后重试。")


@contextmanager
def manager_instance_guard():
    """Keep a single manager for this workspace; child run processes are separate."""
    handle = None
    kernel = None
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateMutexW
        create.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        create.restype = ctypes.c_void_p
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel.CloseHandle.restype = ctypes.c_int
        identity = _manager_workspace_identity()
        handle = create(None, False, "Local\\CodexReplayManager_" + identity)
        if not handle:
            raise OSError("无法取得管理器窗口锁，请稍后重试。")
        if ctypes.get_last_error() == 183:
            kernel.CloseHandle(handle)
            user = ctypes.WinDLL("user32", use_last_error=True)
            user.FindWindowExW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p]
            user.FindWindowExW.restype = ctypes.c_void_p
            user.GetPropW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
            user.GetPropW.restype = ctypes.c_void_p
            user.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user.SetForegroundWindow.argtypes = [ctypes.c_void_p]
            user.SetForegroundWindow.restype = ctypes.c_int
            property_name = "CodexReplayManagerWorkspace_" + identity
            window = None
            previous = None
            seen = set()
            while True:
                candidate = user.FindWindowExW(None, previous, "TkTopLevel", None)
                if not candidate or candidate in seen:
                    break
                seen.add(candidate)
                if user.GetPropW(candidate, property_name) == 1:
                    window = candidate
                    break
                previous = candidate
            if not window:
                raise OSError("本目录的管理器已经运行，但窗口尚未就绪；请稍后重试或从任务栏打开原窗口。")
            user.ShowWindow(window, 9)
            if not user.SetForegroundWindow(window):
                raise OSError("本目录的管理器已经运行，但暂时无法置前；请从任务栏打开原窗口。")
            yield False
            return
    try:
        yield True
    finally:
        if handle is not None:
            kernel.CloseHandle(handle)


def _main_window() -> int:
    root = tk.Tk()
    root.withdraw()
    try:
        instances = load_instances()
    except ValueError as exc:
        messagebox.showerror("无法打开多台管理器", str(exc), parent=root)
        root.destroy()
        return 1
    try:
        # First launch migrates once; later launches only validate or attach
        # newly registered instances. It never changes Android login sessions.
        shared_accounts.initialize(BASE, instances)
        Manager(root, instances)
    except credential_store.CredentialStoreError:
        messagebox.showerror("账号资料暂不可用", "共享账号库无法安全读取，请保留现有文件并检查；未修改账号或登录。", parent=root)
        root.destroy()
        return 1
    try:
        register_manager_window(root)
    except OSError as exc:
        messagebox.showerror("无法打开多台管理器", str(exc), parent=root)
        root.destroy()
        return 1
    root.deiconify()
    root.mainloop()
    return 0


def main() -> int:
    try:
        with manager_instance_guard() as acquired:
            return _main_window() if acquired else 0
    except OSError as exc:
        root = tk.Tk()
        root.withdraw()
        try:
            messagebox.showerror("管理器暂时无法打开", str(exc), parent=root)
        finally:
            root.destroy()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
