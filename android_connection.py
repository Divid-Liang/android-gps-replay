"""Bounded, per-device Android connections with safe read retries.

No command, standard input, page contents or raw ADB output is retained in an
exception or status event. Mutation commands are dispatched at most once.
The caller supplies the configured absolute SDK adb path and exact instance ID.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import re
import subprocess
import threading
import time


HIDDEN_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
MAX_READ_ATTEMPTS = 3
DEFAULT_CONNECTION_WAIT = 8.0
POLL_INTERVAL = 0.35
IDENTITY_TTL_SECONDS = 2.0
_VERIFIED = {}
_CACHE_LOCK = threading.Lock()


def clear_cache():
    """Discard process-local readiness hints, e.g. after an explicit root switch."""
    with _CACHE_LOCK:
        _VERIFIED.clear()


def _cache_key(adb, serial, expected_avd):
    return (adb, serial, expected_avd)


def _remember(adb, serial, expected_avd):
    with _CACHE_LOCK:
        _VERIFIED[_cache_key(adb, serial, expected_avd)] = time.monotonic()


def _forget(adb, serial, expected_avd):
    with _CACHE_LOCK:
        _VERIFIED.pop(_cache_key(adb, serial, expected_avd), None)


def _recent(adb, serial, expected_avd):
    with _CACHE_LOCK:
        checked = _VERIFIED.get(_cache_key(adb, serial, expected_avd))
    return checked is not None and 0 <= time.monotonic() - checked < IDENTITY_TTL_SECONDS


class ConnectionError(RuntimeError):
    """A Chinese explanation plus a stable code and non-sensitive metadata."""

    def __init__(self, code, message, details=None):
        self.code = str(code)
        self.message = str(message)
        self.details = dict(details or {})
        super().__init__(self.message)


def _seconds(value, name):
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise ConnectionError("invalid_configuration", f"{name}必须为有限正数。") from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise ConnectionError("invalid_configuration", f"{name}必须为有限正数。")
    return seconds


def _configuration(adb, serial, expected_avd=None):
    executable = Path(adb).expanduser()
    if not executable.is_absolute():
        raise ConnectionError("invalid_configuration", "安卓连接工具必须使用本机配置的完整路径。")
    if not re.fullmatch(r"emulator-\d{4}", str(serial)):
        raise ConnectionError("invalid_configuration", "模拟器编号格式无效，未发送安卓命令。")
    port = int(str(serial).split("-", 1)[1])
    if not 5554 <= port <= 5682 or port % 2:
        raise ConnectionError("invalid_configuration", "模拟器端口不在已配置的本机范围。")
    if expected_avd is not None and not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", str(expected_avd)):
        raise ConnectionError("invalid_configuration", "模拟器名称配置无效，未发送安卓命令。")
    return str(executable.resolve()), str(serial)


def _check_environment(env):
    values = os.environ if env is None else env
    if any(values.get(name) for name in ("ADB_SERVER_SOCKET", "ANDROID_ADB_SERVER_ADDRESS",
                                        "ANDROID_ADB_SERVER_PORT", "ADB_SERVER_PORT")):
        raise ConnectionError("invalid_configuration", "检测到自定义安卓调试服务；请使用本机标准连接配置。")


def _check_cancelled(cancelled, serial):
    if cancelled is not None and cancelled():
        raise ConnectionError("cancelled", "已停止等待本台模拟器。", {"serial": serial})


def _emit(callback, code, message, serial, state="unknown"):
    if callback is not None:
        callback({"code": code, "message": message, "serial": serial, "state": state})


def _raw(adb, serial, args, env, timeout, input_data=None):
    # Never interpolate a shell command or copy any output into diagnostics.
    return subprocess.run([adb, "-s", serial, *args], env=env, input=input_data,
                          capture_output=True, timeout=timeout, creationflags=HIDDEN_CONSOLE,
                          shell=False, check=False)


def _text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value if isinstance(value, str) else ""


def _failure(result, serial, args=None):
    """Classify locally, then discard the potentially sensitive raw response."""
    combined = (_text(result.stderr) + "\n" + _text(result.stdout)).lower()
    details = {"serial": serial, "returncode": int(result.returncode)}
    if "unauthorized" in combined or "authentication required" in combined:
        return ConnectionError("unauthorized", "本台模拟器尚未授权安卓调试连接，请在模拟器内确认。", details)
    if any(part in combined for part in ("permission denied", "not permitted", "requires root")):
        return ConnectionError("permission_denied", "本台已连接，但当前安卓操作缺少所需权限。", details)
    if re.search(r"device\b[^\n]{0,100}(?:not found|offline|not available)|no devices?", combined) or any(
            part in combined for part in ("transport error", "transport is closing", "transport not found",
                                         "connection reset", "connection refused", "connection closed",
                                         "error: closed", "protocol fault", "cannot connect", "failed to connect")):
        return ConnectionError("transport_unavailable", "本台模拟器连接暂时中断，正在等待重新连接。", details)
    if args is not None and _ui_read(args) and (
            not combined.strip() or any(part in combined for part in (
                "could not get idle state", "null root node", "uiautomation not connected",
                "could not get window hierarchy", "could not dump window hierarchy",
                "waiting for idle state", "uiautomationconnection is not connected",
            ))):
        return ConnectionError("page_busy", "本台已连接，但页面读取暂未返回有效结果，正在有限重试读取。", details)
    return ConnectionError("command_failed", f"本台安卓操作未完成（退出码 {int(result.returncode)}），连接状态将单独核验。", details)


def _probe(adb, serial, env, expected_avd, deadline, require_boot=False):
    details = {"serial": serial, "state": "unknown", "avd": None, "ready": False,
               "code": "transport_unavailable", "message": "尚未确认本台模拟器连接。"}
    def call(args):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired("android connection check", 0)
        return _raw(adb, serial, args, env, min(3.0, remaining))
    try:
        result = call(["get-state"])
        if result.returncode:
            failure = _failure(result, serial)
            details.update(code=failure.code, message=failure.message)
            return details
        state = _text(result.stdout).strip()
        details["state"] = state if state in {"device", "offline", "unauthorized", "bootloader", "recovery"} else "unknown"
        if state != "device":
            if state == "unauthorized":
                details.update(code="unauthorized", message="本台模拟器尚未授权安卓调试连接。")
            else:
                details["message"] = "本台模拟器正在重新连接，尚未收到可用的安卓响应。"
            return details
        result = call(["shell", "getprop", "ro.boot.qemu.avd_name"])
        if result.returncode:
            failure = _failure(result, serial)
            details.update(code=failure.code, message=failure.message)
            return details
        actual = _text(result.stdout).strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", actual):
            details.update(code="identity_unavailable", message="本台安卓连接已响应，正在等待设备身份信息。")
            return details
        details["avd"] = actual
        if expected_avd is not None and actual != expected_avd:
            details.update(code="wrong_device", message="当前端口连接的模拟器与本实例配置不符，已停止操作。")
            return details
        if require_boot:
            result = call(["shell", "getprop", "sys.boot_completed"])
            if result.returncode:
                failure = _failure(result, serial)
                details.update(code=failure.code, message=failure.message)
                return details
            if _text(result.stdout).strip() != "1":
                details.update(code="booting", message="本台模拟器已连接，正在等待安卓启动完成。")
                return details
        details.update(ready=True, code="ok", message="本台模拟器已连接并通过设备身份核验。")
    except subprocess.TimeoutExpired:
        details.update(code="connection_timeout", message="本台模拟器连接检查响应较慢，正在等待。")
    except OSError:
        details.update(code="adb_unavailable", message="无法启动本机配置的安卓连接工具，请检查 SDK 组件。")
    return details


def probe(adb, serial, *, env=None, expected_avd=None, timeout=5, require_boot=False):
    """Read only this instance. Never enumerate or query another emulator."""
    adb, serial = _configuration(adb, serial, expected_avd)
    _check_environment(env)
    seconds = _seconds(timeout, "连接检查时间")
    return _probe(adb, serial, env, expected_avd, time.monotonic() + seconds, require_boot)


def wait_ready(adb, serial, *, env=None, expected_avd=None, timeout=45,
               stable_samples=2, interval=0.5, cancelled=None, on_status=None,
               require_boot=False):
    """Wait for consecutive exact-device probes, bounded by one shared deadline."""
    adb, serial = _configuration(adb, serial, expected_avd)
    _check_environment(env)
    seconds = _seconds(timeout, "连接等待时间")
    interval = _seconds(interval, "连接检查间隔")
    if type(stable_samples) is not int or not 1 <= stable_samples <= 5:
        raise ConnectionError("invalid_configuration", "连续连接检查次数必须为 1 到 5。")
    deadline, stable, last_code = time.monotonic() + seconds, 0, None
    result = {"code": "connection_timeout", "message": "尚未收到本台模拟器响应。", "state": "unknown"}
    while time.monotonic() < deadline:
        _check_cancelled(cancelled, serial)
        result = _probe(adb, serial, env, expected_avd, deadline, require_boot)
        _check_cancelled(cancelled, serial)
        if result["code"] in {"wrong_device", "unauthorized", "adb_unavailable", "permission_denied"}:
            raise ConnectionError(result["code"], result["message"], {"serial": serial, "state": result["state"]})
        if result["ready"]:
            stable += 1
            if stable >= stable_samples:
                _remember(adb, serial, expected_avd)
                _emit(on_status, "connected", result["message"], serial, "device")
                return result
        else:
            stable = 0
            _forget(adb, serial, expected_avd)
        code = "confirming_connection" if result["ready"] else result["code"]
        if code != last_code:
            _emit(on_status, code, "正在连续确认本台模拟器连接。" if result["ready"] else result["message"], serial, result["state"])
            last_code = code
        remaining = deadline - time.monotonic()
        if remaining > 0:
            # Small slices let closing the manager cancel waits promptly.
            delay = min(interval, remaining)
            end = time.monotonic() + delay
            while time.monotonic() < end:
                _check_cancelled(cancelled, serial)
                time.sleep(max(0, min(0.1, end - time.monotonic())))
    _check_cancelled(cancelled, serial)
    _forget(adb, serial, expected_avd)
    code = "boot_timeout" if result.get("code") == "booting" else "connection_timeout"
    if code == "boot_timeout":
        message = "本台模拟器已连接，但安卓启动等待超时，请检查对应窗口。"
    elif result.get("ready"):
        message = "本台模拟器已响应，但连续稳定检查尚未通过；未发送后续操作。"
    elif result.get("code") == "identity_unavailable":
        message = "本台安卓连接已响应，但设备身份信息尚未稳定；未发送后续操作。"
    else:
        message = "等待本台连接达到上限。最近检查：" + result["message"] + " 请检查对应模拟器窗口后重试。"
    raise ConnectionError(code, message,
                          {"serial": serial, "state": result.get("state", "unknown"), "last_code": result["code"]})


def _ui_read(args):
    if not args or args[0] != "shell":
        return False
    command = list(args[1:])
    while command and command[0] in {"-tt", "-t", "-T"}:
        command = command[1:]
    if len(command) == 1:
        command = command[0].split()
    return command == ["uiautomator", "dump", "/dev/tty"]


def _retryable_read(args):
    """Conservative allowlist: mislabelled clicks and submissions never replay."""
    if not args:
        return False
    if args in (["get-state"], ["get-serialno"], ["emu", "avd", "name"]):
        return True
    if args == ["exec-out", "screencap", "-p"]:
        return True
    if args[0] != "shell" or len(args) < 2:
        return False
    command = args[1:]
    while command and command[0] in {"-tt", "-t", "-T"}:
        command = command[1:]
    if any(re.search(r"[;|&`$<>\n\r]", item) for item in command):
        return False
    if len(command) == 1:
        # Existing clients pass compound read commands as one shell argument.
        # Accept no shell expansions, pipelines or command separators.
        if re.search(r"[;|&`$<>\n\r]", command[0]):
            return False
        command = command[0].split()
    if not command:
        return False
    if command[0] in {"getprop", "id", "pidof"}:
        return True
    if command[0] == "date":
        return (len(command) == 1 or (len(command) == 2
                and re.fullmatch(r"\+[A-Za-z0-9%:._/+-]{1,100}", command[1]) is not None))
    if command[0] == "dumpsys":
        return (len(command) == 2 or command[1:3] in (
            ["activity", "activities"], ["window", "windows"],
        ) or (len(command) == 3 and command[1] == "package"))
    if command[:2] in (["wm", "size"], ["wm", "density"]) and len(command) == 2:
        return True
    if command[:2] == ["uiautomator", "dump"] and command[-1:] == ["/dev/tty"]:
        return True
    if command[:2] == ["settings", "get"] or command[:2] in (["pm", "path"], ["pm", "list"]):
        return True
    return False


def execute(adb, serial, args, *, env=None, expected_avd=None, timeout=10,
            read_only=True, cancelled=None, on_status=None, total_timeout=None,
            input_data=None):
    """Execute on an exact device; only known safe reads can be retried.

    Input bytes are passed only through stdin, never persisted. Once a mutation
    is sent, any ambiguous transport failure stops with operation_uncertain.
    Cancellation stops pending waits; an in-flight adb call has its own timeout.
    """
    adb, serial = _configuration(adb, serial, expected_avd)
    _check_environment(env)
    per_attempt = _seconds(timeout, "安卓操作时间")
    budget = _seconds(total_timeout if total_timeout is not None else max(20, per_attempt * 2 + 6), "安卓总等待时间")
    if not isinstance(args, (list, tuple)) or not args or any(not isinstance(item, str) or "\x00" in item for item in args) or args[0].startswith("-"):
        raise ConnectionError("invalid_configuration", "安卓操作参数格式无效，未发送命令。")
    if input_data is not None and not isinstance(input_data, bytes):
        raise ConnectionError("invalid_configuration", "安卓标准输入必须使用字节数据。")
    args = list(args)
    can_retry = bool(read_only and input_data is None and _retryable_read(args))
    deadline = time.monotonic() + budget
    attempts = MAX_READ_ATTEMPTS if can_retry else 1
    last_error = None
    for attempt in range(1, attempts + 1):
        _check_cancelled(cancelled, serial)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if not can_retry or not _recent(adb, serial, expected_avd):
            wait_ready(adb, serial, env=env, expected_avd=expected_avd,
                       timeout=min(DEFAULT_CONNECTION_WAIT, remaining), stable_samples=2,
                       interval=POLL_INTERVAL, cancelled=cancelled, on_status=on_status)
        _check_cancelled(cancelled, serial)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            result = _raw(adb, serial, args, env, min(per_attempt, remaining), input_data)
            _check_cancelled(cancelled, serial)
            if result.returncode == 0:
                return result.stdout if isinstance(result.stdout, bytes) else _text(result.stdout).encode("utf-8")
            error = _failure(result, serial, args)
        except subprocess.TimeoutExpired:
            error = ConnectionError("command_timeout", "本台已通过连接检查，当前安卓操作响应超时。", {"serial": serial, "attempt": attempt})
        except OSError:
            raise ConnectionError("adb_unavailable", "无法启动本机配置的安卓连接工具，请检查 SDK 组件。", {"serial": serial}) from None
        last_error = error
        _forget(adb, serial, expected_avd)
        if not can_retry:
            if error.code in {"transport_unavailable", "command_timeout"}:
                raise ConnectionError("operation_uncertain", "本次操作已发送，但未收到完整确认；已停止自动重发，请检查应用当前状态。", {"serial": serial, "cause": error.code}) from None
            raise error
        if error.code not in {"transport_unavailable", "command_timeout", "page_busy"} or attempt >= attempts or time.monotonic() >= deadline:
            raise error
        _emit(on_status, "page_busy" if error.code in {"command_timeout", "page_busy"} else "reconnecting",
              "安卓页面响应较慢，正在有限重试读取。" if error.code in {"command_timeout", "page_busy"} else "连接短暂中断，正在重新核验本台设备。", serial)
    if last_error is not None:
        raise last_error
    raise ConnectionError("connection_timeout", "本台模拟器连接检查已到等待上限，尚未发送后续操作。", {"serial": serial})
