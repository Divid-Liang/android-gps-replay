"""Conservative, memory-only dashboard labels and an existing-window shortcut.

Importing this module never reads task files, contacts Android, or opens a UI.
The shortcut can only restore/focus one verified, already existing emulator.
"""
from __future__ import annotations

import ctypes
import math
import os
from pathlib import Path
import re
import time


HEALTH_FRESH_SECONDS = 35
_TASK_STATES = frozenset({"none", "alive", "finished", "exited", "unknown"})
_HISTORY_PREFIXES = ("上次任务", "本地历史", "上次本地任务")
_PENDING = ("待确认", "待处理", "尚未确认", "尚需核对", "需核对", "需要核对", "待核对",
            "尚未核验", "未核验", "待核验", "需要检查", "待检查", "需要处理", "未确认完成")


def _text(value):
    try:
        value = value.get() if callable(getattr(value, "get", None)) else value
    except Exception:
        return ""
    return value[:4096] if isinstance(value, str) else ""


def _task_state(key, depth=0):
    if depth >= 4 or not isinstance(key, (list, tuple)) or len(key) != 2:
        return None, False
    if isinstance(key[1], str) and key[1] in _TASK_STATES:
        return key[1], False
    state, native_pending = _task_state(key[0], depth + 1)
    flags = key[1]
    native_pending = native_pending or (isinstance(flags, (list, tuple))
                                         and bool(flags) and all(type(x) is bool for x in flags)
                                         and any(flags))
    return state, native_pending


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def dashboard_state(row, now=None):
    """Return display classifications from supplied observations, with no I/O.

    Connection and task classifications are independent. "Working" never
    claims an actual running page, completed distance, or platform score.
    """
    row = row if isinstance(row, dict) else {}
    status, health = _text(row.get("status")), _text(row.get("health"))
    code, sampled = row.get("health_code"), row.get("health_checked_monotonic")
    now = time.monotonic() if now is None else now
    valid_clock = _finite(now) and now >= 0 and _finite(sampled) and 0 <= sampled <= now
    fresh = valid_clock and now - sampled < HEALTH_FRESH_SECONDS
    if valid_clock and (not fresh or "过期" in health):
        connection, connection_text = "stale", "状态过期"
    elif not fresh:
        connection, connection_text = "unknown", "尚未检查" if sampled is None else "待检查"
    elif code == "ok" and re.match(r"^\s*(?:连接[：:]\s*)?已连接(?:$|[\s·（(；;，,])", health):
        connection, connection_text = "ok", "已连接"
    elif code in {"not_connected", "offline"}:
        connection, connection_text = "offline", "未连接"
    elif code in {"wrong_device", "unauthorized", "permission_denied", "adb_unavailable", "invalid_configuration"}:
        connection, connection_text = "attention", "连接需查看"
    elif code in {"reconnecting", "booting", "confirming_connection", "connection_timeout", "transport_unavailable"}:
        connection, connection_text = "unknown", "等待连接"
    else:
        connection, connection_text = "unknown", "待检查"

    local_state, native_pending = _task_state(row.get("task_view_key"))
    historical = status.startswith(_HISTORY_PREFIXES)
    # A negative statement must not become an alarm merely for containing the
    # word "处理"; only an explicit event/prefix or pending history qualifies.
    explicit_alert = row.get("event_kind") in {"attention", "error"} or status.startswith(("需要处理：", "需要处理:"))
    history_detail = re.sub(r"(?:不需要|无需|不需)(?:人工)?(?:处理|核对|检查|确认|核验)", "", status)
    history_pending = historical and any(token in history_detail for token in _PENDING)
    if explicit_alert and not historical:
        task, task_text, alert = "attention", "需要处理", True
    elif row.get("busy") is True:
        task, task_text, alert, historical = "working", "操作中", False, False
    elif historical:
        task, task_text, alert = ("history", "历史待核对", True) if history_pending else ("history", "本地历史", False)
    elif native_pending or local_state in {"unknown", "exited"}:
        task, task_text, alert = "attention", "状态待核对", True
    elif local_state == "alive":
        task, task_text, alert = "working", "操作中", False
    elif local_state == "finished":
        task, task_text, alert = "history", "本地历史", False
        historical = True
    else:
        task, task_text, alert = "idle", "空闲", False
    return {"connection": connection, "connection_text": connection_text,
            "task": task, "task_text": task_text, "alert": alert, "historical": historical}


def _configure_windows_api(user, kernel):
    user.EnumWindows.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    user.EnumWindows.restype = ctypes.c_int
    user.IsWindow.argtypes = [ctypes.c_void_p]
    user.IsWindow.restype = ctypes.c_int
    user.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    user.GetWindowTextW.restype = ctypes.c_int
    user.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    user.GetWindowThreadProcessId.restype = ctypes.c_ulong
    user.IsIconic.argtypes = [ctypes.c_void_p]
    user.IsIconic.restype = ctypes.c_int
    user.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user.ShowWindow.restype = ctypes.c_int
    user.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    user.SetForegroundWindow.restype = ctypes.c_int
    kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel.WaitForSingleObject.restype = ctypes.c_uint32
    kernel.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel.QueryFullProcessImageNameW.restype = ctypes.c_int
    kernel.GetProcessTimes.argtypes = [ctypes.c_void_p] * 5
    kernel.GetProcessTimes.restype = ctypes.c_int
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.CloseHandle.restype = ctypes.c_int


def _canonical_file(path):
    resolved = Path(path).resolve(strict=True)
    return os.path.normcase(str(resolved)) if resolved.is_file() else None


def _window_identity(user, kernel, window, expected_title, allowed_images):
    if not user.IsWindow(window):
        return None
    title = ctypes.create_unicode_buffer(512)
    if not user.GetWindowTextW(window, title, len(title)) or title.value != expected_title:
        return None
    pid = ctypes.c_ulong()
    if not user.GetWindowThreadProcessId(window, ctypes.byref(pid)) or not pid.value:
        return None
    handle = kernel.OpenProcess(0x00100000 | 0x1000, False, pid.value)
    if not handle:
        return None
    try:
        if kernel.WaitForSingleObject(handle, 0) != 258:
            return None
        path, size = ctypes.create_unicode_buffer(32768), ctypes.c_ulong(32768)
        if not kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
            return None
        image = _canonical_file(path.value)
        if image not in allowed_images:
            return None
        created, exited, system, user_time = (ctypes.c_uint64() for _ in range(4))
        if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                      ctypes.byref(system), ctypes.byref(user_time)) or not created.value:
            return None
        if kernel.WaitForSingleObject(handle, 0) != 258:
            return None
        return pid.value, created.value, image
    finally:
        kernel.CloseHandle(handle)


def focus_existing_emulator(instance, sdk_root: Path) -> bool:
    """Focus exactly one existing trusted SDK window; never launch or use ADB.

    Identity is checked while enumerating, before restoring, and immediately
    before activation. Failure or ambiguous ownership returns False, including
    Windows refusing to bring the requested window into the foreground.
    """
    if os.name != "nt":
        return False
    try:
        avd, serial = instance.avd_name, instance.serial
        if (not isinstance(avd, str) or re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", avd) is None
                or not isinstance(serial, str) or re.fullmatch(r"emulator-[0-9]{4,5}", serial) is None):
            return False
        port = int(serial.rsplit("-", 1)[1])
        if not 1 <= port <= 65535:
            return False
        sdk_root = Path(sdk_root).resolve(strict=True)
        images = [sdk_root / "emulator" / "emulator.exe",
                  sdk_root / "emulator" / "qemu" / "windows-x86_64" / "qemu-system-x86_64.exe"]
        allowed = {_canonical_file(path) for path in images
                   if path.is_file() and path.resolve(strict=True) == path.absolute()}
        allowed.discard(None)
        if not allowed:
            return False
        title = f"Android Emulator - {avd}:{port}"
        user = ctypes.WinDLL("user32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        _configure_windows_api(user, kernel)
        candidates = []

        @ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
        def collect(window, _argument):
            try:
                identity = _window_identity(user, kernel, window, title, allowed)
                if identity is not None:
                    candidates.append((window, identity))
            except Exception:
                pass
            return 1

        if not user.EnumWindows(collect, None) or len(candidates) != 1:
            return False
        window, identity = candidates[0]
        if _window_identity(user, kernel, window, title, allowed) != identity:
            return False
        if user.IsIconic(window):
            user.ShowWindow(window, 9)
        if _window_identity(user, kernel, window, title, allowed) != identity:
            return False
        return bool(user.SetForegroundWindow(window))
    except Exception:
        return False
