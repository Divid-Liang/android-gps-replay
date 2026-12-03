"""Open a fixed emulator window without account, location or task actions.

This module has its own small launch guard and public process record. Existing
task records and native locks are deliberately outside this service's scope.
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import time
import uuid

import android_connection
from manager_dashboard import focus_existing_emulator
from manager_tasks import process_identity


BASE = Path(__file__).resolve().parent
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class WindowError(ValueError):
    pass


def _result(state, message):
    return {"state": state, "message": message}


def _configuration(instance):
    identifier = instance.identifier
    if not isinstance(identifier, str) or not re.fullmatch(r"[0-9]{2}", identifier) or not 1 <= int(identifier) <= 20:
        raise WindowError("模拟器编号配置不正确，请检查实例清单。")
    port = 5560 + (int(identifier) - 1) * 2
    avd = "Codex_GPS_Test_API35" if identifier == "01" else f"Codex_GPS_Account{identifier}_API35"
    directory = BASE if identifier == "01" else BASE / "instances" / identifier
    if (instance.serial != f"emulator-{port}" or instance.avd_name != avd
            or Path(os.path.abspath(instance.directory)) != directory
            or Path(instance.directory).resolve(strict=True) != directory
            or type(instance.memory_mb) is not int or not 512 <= instance.memory_mb <= 32768):
        raise WindowError("模拟器目录、设备或内存配置与本台不符，未打开其他设备。")
    settings = directory / "local_setup.json"
    if settings.is_symlink() or settings.stat().st_size > 2097152:
        raise WindowError("本台启动配置不可用，请检查本机环境。")
    payload = json.loads(settings.read_text(encoding="utf-8-sig"))
    value = payload.get("sdk_root") if isinstance(payload, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise WindowError("本台没有配置安卓组件目录。")
    sdk = Path(os.path.expandvars(value)).expanduser().resolve(strict=True)
    suffix = ".exe" if os.name == "nt" else ""
    emulator, adb = sdk / "emulator" / ("emulator" + suffix), sdk / "platform-tools" / ("adb" + suffix)
    if any(not p.is_file() or p.resolve(strict=True) != p.absolute() for p in (emulator, adb)):
        raise WindowError("本台配置的安卓组件缺失，请检查本机环境。")
    avd_home = Path.home() / ".android" / "avd"
    ini = avd_home / (avd + ".ini")
    if not ini.is_file() or ini.is_symlink():
        raise WindowError("本台模拟设备配置缺失，未新建或重置设备。")
    env = os.environ.copy()
    env.update(ANDROID_HOME=str(sdk), ANDROID_SDK_ROOT=str(sdk), ANDROID_AVD_HOME=str(avd_home))
    return directory, sdk, emulator, adb, env, port


@contextmanager
def _launch_guard(directory):
    """Only this pure-window service's launches share this guard."""
    digest = hashlib.sha256(os.path.normcase(str(directory)).encode("utf-8")).hexdigest()
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        kernel.CreateMutexW.restype = ctypes.c_void_p
        kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel.WaitForSingleObject.restype = ctypes.c_uint32
        kernel.ReleaseMutex.argtypes = [ctypes.c_void_p]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel.CreateMutexW(None, False, "Local\\CodexEmulatorWindow_" + digest)
        if not handle:
            raise WindowError("暂时无法取得本台窗口操作权限，请稍后重试。")
        owned = False
        try:
            owned = kernel.WaitForSingleObject(handle, 0) in (0, 128)
            if not owned:
                raise WindowError("本台正在打开窗口，请等待；不会重复启动。")
            yield
        finally:
            if owned:
                kernel.ReleaseMutex(handle)
            kernel.CloseHandle(handle)
    else:
        import fcntl
        cache = _cache(directory)
        path = cache / ".emulator-window.guard"
        if path.is_symlink():
            raise WindowError("窗口操作标记不可用，请检查诊断。")
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise WindowError("本台正在打开窗口，请等待；不会重复启动。") from None
            yield
        finally:
            os.close(descriptor)


def _cache(directory):
    cache = directory / "setup-cache"
    cache.mkdir(exist_ok=True)
    if cache.resolve(strict=True) != cache.absolute() or not cache.is_dir():
        raise WindowError("本台诊断目录不可用，请保留现有文件并检查。")
    return cache


def _port_present(port):
    for number in (port, port + 1):
        for host in ("127.0.0.1", "::1"):
            try:
                with socket.create_connection((host, number), timeout=0.15):
                    return True
            except OSError:
                pass
    return False


def _window_present(instance):
    """Any exact-title window inhibits a second launch; never focus by title."""
    if os.name != "nt":
        return False
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    user.GetWindowTextW.restype = ctypes.c_int
    callback_type = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
    user.EnumWindows.argtypes = [callback_type, ctypes.c_void_p]
    user.EnumWindows.restype = ctypes.c_int
    title = f"Android Emulator - {instance.avd_name}:{instance.serial.split('-', 1)[1]}"
    found = []

    @callback_type
    def collect(window, _argument):
        text = ctypes.create_unicode_buffer(512)
        if user.GetWindowTextW(window, text, len(text)) and text.value == title:
            found.append(window)
        return 1

    if not user.EnumWindows(collect, None):
        raise WindowError("暂时无法检查已有窗口，请从任务栏打开后重试。")
    return bool(found)


def _available_memory_mb():
    class Memory(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
            (name, ctypes.c_uint64) for name in ("total", "available", "total_page", "available_page", "total_virtual", "available_virtual", "extended")]
    if os.name != "nt":
        raise WindowError("此窗口入口只支持当前Windows环境。")
    value = Memory()
    value.length = ctypes.sizeof(value)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(Memory)]
    kernel.GlobalMemoryStatusEx.restype = ctypes.c_int
    if not kernel.GlobalMemoryStatusEx(ctypes.byref(value)):
        raise WindowError("暂时无法确认可用内存，请稍后重试。")
    return value.available // (1024 * 1024)


def _read_launch(directory, instance):
    path = _cache(directory) / "emulator-window-process.json"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or not 0 < info.st_size < 4096):
        raise WindowError("先前窗口启动记录待核对，未重复启动。")
    saved = json.loads(path.read_text(encoding="ascii"))
    if not isinstance(saved, dict) or saved.get("serial") != instance.serial or saved.get("avd_name") != instance.avd_name:
        raise WindowError("先前窗口启动记录待核对，未重复启动。")
    if saved.get("state") in {"not_spawned", "exited"}:
        return None
    if saved.get("state") == "launching":
        raise WindowError("先前窗口启动结果尚未确认，请先检查任务栏；未重复启动。")
    if (saved.get("state") != "bound" or type(saved.get("pid")) is not int or not 0 < saved["pid"] <= 0xffffffff
            or not isinstance(saved.get("created"), str) or re.fullmatch(r"[0-9a-f]{16}", saved["created"]) is None
            or saved["created"] == "0000000000000000"):
        raise WindowError("先前窗口启动记录待核对，未重复启动。")
    actual = process_identity(saved["pid"])
    if actual.get("state") == "exited":
        return None
    created = actual.get("created")
    if (actual.get("state") == "alive" and isinstance(created, str)
            and re.fullmatch(r"[0-9a-f]{16}", created) and created != "0000000000000000"
            and created != saved["created"]):
        return None
    return saved


def _write_launch(directory, instance, process=None, *, unspawned=False):
    path = _cache(directory) / "emulator-window-process.json"
    if path.is_symlink():
        raise WindowError("窗口启动记录不可用，请检查诊断。")
    payload = {"state": "launching", "serial": instance.serial, "avd_name": instance.avd_name}
    if unspawned:
        payload["state"] = "not_spawned"
    elif process is not None:
        identity = process_identity(process.pid)
        created = identity.get("created")
        if (identity.get("state") == "alive" and isinstance(created, str)
                and re.fullmatch(r"[0-9a-f]{16}", created) and created != "0000000000000000"):
            payload.update(state="bound", pid=process.pid, created=identity["created"])
        elif process.poll() is not None:
            payload["state"] = "exited"
    temporary = path.with_name(".emulator-window-" + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="ascii") as stream:
            json.dump(payload, stream, ensure_ascii=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def open_emulator(instance, *, cancelled=None, on_status=None, timeout=20):
    """Return a safe UI result; opening never uses saved accounts or run locks.

    The bounded wait is for the native window, not Android boot completion.
    Cancellation after launch leaves the emulator running and its record intact.
    """
    cancelled = cancelled or (lambda: False)
    try:
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or not 0 <= timeout <= 60:
            raise WindowError("窗口等待时间配置不正确。")
        if cancelled():
            return _result("cancelled", "已取消打开窗口；已有任务保持。")
        directory, sdk, emulator, adb, env, port = _configuration(instance)
        with _launch_guard(directory):
            if cancelled():
                return _result("cancelled", "已取消打开窗口；已有任务保持。")
            if focus_existing_emulator(instance, sdk):
                return _result("opened", "已调出本台模拟器窗口；请本人处理当前页面。")
            if _window_present(instance):
                return _result("existing", "本台窗口已经存在，Windows未允许前置；请从任务栏打开。")
            if _read_launch(directory, instance) is not None:
                return _result("starting", "本台模拟器进程仍存在，窗口尚未显示；不会重复启动。")
            snapshot = android_connection.probe(str(adb), instance.serial, env=env, expected_avd=instance.avd_name, timeout=5)
            if snapshot.get("code") == "wrong_device":
                raise WindowError("此端口上的设备身份与本台不符，未打开或修改设备。")
            if snapshot.get("ready") or _port_present(port) or snapshot.get("state") in {"device", "unauthorized", "bootloader", "recovery", "offline"}:
                return _result("existing", "本台模拟器已启动或正在连接；请从任务栏查看，未重复启动。")
            if snapshot.get("code") != "transport_unavailable" or snapshot.get("state") != "unknown":
                raise WindowError("本台连接状态尚未确认，请点击重新检查；未重复启动模拟器。")
            if _available_memory_mb() < instance.memory_mb + 2048:
                raise WindowError("空闲内存不足以再开本台模拟器，请先关闭闲置应用后重试。")
            if cancelled():
                return _result("cancelled", "已取消打开窗口；已有任务保持。")
            # Recheck just before spawning, after potentially slower memory/ADB reads.
            if _window_present(instance) or _port_present(port):
                return _result("existing", "本台模拟器已开始启动，请等待窗口显示；未重复启动。")
            log_path = _cache(directory) / "emulator-window.log"
            if log_path.is_symlink():
                raise WindowError("窗口诊断文件不可用，请检查诊断。")
            command = [str(emulator), "-avd", instance.avd_name, "-port", str(port),
                       "-gpu", "auto", "-memory", str(instance.memory_mb), "-cores", "4",
                       "-no-snapshot", "-no-boot-anim", "-no-audio", "-change-locale", "zh-CN", "-timezone", "Asia/Shanghai"]
            with log_path.open("ab") as stream:
                _write_launch(directory, instance)
                try:
                    process = subprocess.Popen(command, cwd=str(directory), env=env, stdin=subprocess.DEVNULL,
                                               stdout=stream, stderr=subprocess.STDOUT, creationflags=HIDDEN, shell=False)
                except OSError:
                    _write_launch(directory, instance, unspawned=True)
                    raise
            _write_launch(directory, instance, process)
            if on_status is not None:
                on_status("正在打开本台模拟器窗口，请稍候；已有任务记录保持。")
            deadline = time.monotonic() + timeout
            while True:
                if process.poll() is not None:
                    return _result("attention", "模拟器启动进程已退出，请查看本台窗口诊断；未重置数据。")
                if cancelled():
                    return _result("cancelled", "已停止等待窗口；已启动的模拟器仍保留。")
                if focus_existing_emulator(instance, sdk):
                    return _result("opened", "本台模拟器窗口已打开；安卓可能仍在启动，请稍候。")
                if _window_present(instance):
                    return _result("existing", "本台模拟器窗口已出现；请从任务栏打开，安卓可能仍在启动。")
                if time.monotonic() >= deadline:
                    return _result("starting", "启动请求已发出，窗口仍在准备；请稍候再点打开，不会重复启动。")
                time.sleep(0.2)
    except WindowError as exc:
        return _result("attention", str(exc))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, android_connection.ConnectionError):
        return _result("attention", "暂时无法打开本台模拟器，请检查本机组件和窗口诊断；已有资料保持。")
