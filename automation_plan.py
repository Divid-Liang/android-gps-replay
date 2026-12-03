"""Local, draft-only automation plan storage.

This module neither schedules jobs nor contacts accounts, emulators or devices.
Only public profile identifiers and user-entered planning parameters are saved.
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
import uuid


FILENAME = "automation-plan.json"
MAX_FILE_BYTES = 1048576
MAX_ACCOUNTS = 2048
_FIELDS = frozenset({"schema_version", "status", "timezone", "daily_time", "distance_m",
                     "max_parallel", "weekdays", "last_leg_policy", "accounts"})
_ACCOUNT_FIELDS = frozenset({"account_id", "selected", "instance_id", "target_total_m",
                             "pace_seconds_per_km"})
_READ_ERROR = "计划文件无法安全读取，请保留原文件并检查。"
_WRITE_ERROR = "计划草稿未能保存，请检查工具目录或稍后重试。"


class PlanError(ValueError):
    """A non-sensitive plan validation or storage error."""


class PlanConflict(PlanError):
    def __init__(self):
        super().__init__("计划已在其他窗口修改，请重新打开计划后再保存。")


def default_config() -> dict:
    return {"schema_version": 1, "status": "draft", "timezone": "Asia/Shanghai",
            "daily_time": "", "distance_m": 6000, "max_parallel": 2,
            "weekdays": list(range(7)), "last_leg_policy": "review", "accounts": []}


def validate_config(config) -> dict:
    """Return an independent normalized draft; never perform any I/O."""
    if not isinstance(config, dict) or set(config) != _FIELDS:
        raise PlanError("计划字段不完整或含未知内容，请重新核对设置。")
    if (type(config["schema_version"]) is not int or config["schema_version"] != 1
            or config["status"] != "draft" or config["timezone"] != "Asia/Shanghai"
            or type(config["distance_m"]) is not int or config["distance_m"] != 6000
            or config["last_leg_policy"] != "review"):
        raise PlanError("当前只支持单次6公里的计划草稿，未开放自动执行。")
    daily_time = config["daily_time"]
    if (not isinstance(daily_time, str) or (daily_time != "" and
            (re.fullmatch(r"[0-9]{2}:[0-9]{2}", daily_time) is None
             or not "06:00" <= daily_time <= "21:59"
             or int(daily_time[3:]) > 59))):
        raise PlanError("每天时间请留空或填写06:00—21:59之间的HH:MM。")
    parallel = config["max_parallel"]
    if type(parallel) is not int or not 1 <= parallel <= 3:
        raise PlanError("计划并行台数只能选择1、2或3。")
    weekdays = config["weekdays"]
    if (not isinstance(weekdays, list) or not 1 <= len(weekdays) <= 7
            or any(type(day) is not int or not 0 <= day <= 6 for day in weekdays)
            or len(set(weekdays)) != len(weekdays)):
        raise PlanError("请至少选择一个星期，星期设置不能重复。")
    rows = config["accounts"]
    if not isinstance(rows, list) or len(rows) > MAX_ACCOUNTS:
        raise PlanError("计划账号列表格式不正确或数量过多。")
    normalized, ids = [], set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != _ACCOUNT_FIELDS:
            raise PlanError("账号计划字段不完整或含未知内容。")
        identifier = row["account_id"]
        if (not isinstance(identifier, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,80}", identifier) is None
                or identifier in ids or type(row["selected"]) is not bool):
            raise PlanError("计划账号无效或重复，请重新勾选。")
        instance = row["instance_id"]
        if not isinstance(instance, str) or re.fullmatch(r"[0-9]{2}", instance) is None or not 1 <= int(instance) <= 20:
            raise PlanError("请选择01—20范围内的模拟器编号。")
        target, pace = row["target_total_m"], row["pace_seconds_per_km"]
        if type(target) is not int or not 1000 <= target <= 1000000 or target % 1000:
            raise PlanError("累计目标请填写1—1000之间的整公里数。")
        if type(pace) is not int or not 198 <= pace <= 600:
            raise PlanError("配速请填写3:18—10:00范围内的整秒数。")
        ids.add(identifier)
        normalized.append({"account_id": identifier, "selected": row["selected"],
                           "instance_id": instance, "target_total_m": target,
                           "pace_seconds_per_km": pace})
    return {"schema_version": 1, "status": "draft", "timezone": "Asia/Shanghai",
            "daily_time": daily_time, "distance_m": 6000, "max_parallel": parallel,
            "weekdays": sorted(weekdays), "last_leg_policy": "review", "accounts": normalized}


def _link(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _base(value):
    path = Path(os.path.abspath(value))
    if not path.is_dir() or path.resolve(strict=True) != path:
        raise PlanError(_READ_ERROR)
    for parent in (path, *path.parents):
        if _link(parent.lstat()):
            raise PlanError(_READ_ERROR)
    return path


def _identity(info):
    birth = getattr(info, "st_birthtime_ns", info.st_ctime_ns) if os.name == "nt" else info.st_ctime_ns
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, birth,
            info.st_mode, getattr(info, "st_file_attributes", 0))


def _raw(path):
    try:
        before = path.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(before.st_mode) or _link(before)
            or not 0 < before.st_size <= MAX_FILE_BYTES):
        raise PlanError(_READ_ERROR)
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "rb") as stream:
        if _identity(os.fstat(stream.fileno())) != _identity(before):
            raise PlanError(_READ_ERROR)
        raw = stream.read(MAX_FILE_BYTES + 1)
        if _identity(os.fstat(stream.fileno())) != _identity(before):
            raise PlanError(_READ_ERROR)
    if len(raw) > MAX_FILE_BYTES or _identity(path.lstat()) != _identity(before):
        raise PlanError(_READ_ERROR)
    return raw


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise PlanError(_READ_ERROR)
        result[key] = value
    return result


def _decode(raw):
    if raw is None:
        return {"config": default_config(), "revision": None}
    try:
        config = validate_config(json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_pairs))
    except (ValueError, UnicodeError, TypeError, OverflowError, RecursionError):
        raise PlanError(_READ_ERROR) from None
    return {"config": config, "revision": hashlib.sha256(raw).hexdigest()}


def load(base):
    """Read a draft without creating files or changing any account selection."""
    try:
        return _decode(_raw(_base(base) / FILENAME))
    except PlanError:
        raise
    except (OSError, ValueError, TypeError, RuntimeError):
        raise PlanError(_READ_ERROR) from None


@contextmanager
def _guard(base):
    digest = hashlib.sha256(os.path.normcase(str(base)).encode("utf-8")).hexdigest()
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        kernel.CreateMutexW.restype = ctypes.c_void_p
        kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel.WaitForSingleObject.restype = ctypes.c_uint32
        kernel.ReleaseMutex.argtypes = [ctypes.c_void_p]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel.CreateMutexW(None, False, "Local\\CodexAutomationDraft_" + digest)
        if not handle:
            raise PlanError(_WRITE_ERROR)
        acquired = False
        try:
            acquired = kernel.WaitForSingleObject(handle, 2000) in (0, 128)
            if not acquired:
                raise PlanError("计划正在其他窗口保存，请稍后重试。")
            yield
        finally:
            if acquired:
                kernel.ReleaseMutex(handle)
            kernel.CloseHandle(handle)
        return
    import fcntl
    path = base / ".automation-plan.guard"
    if path.exists() and _link(path.lstat()):
        raise PlanError(_WRITE_ERROR)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        deadline = time.monotonic() + 2
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise PlanError("计划正在其他窗口保存，请稍后重试。") from None
                time.sleep(.02)
        yield
    finally:
        os.close(descriptor)


def save(base, config, *, expected_revision):
    """Atomically save a draft only if the previously loaded revision matches."""
    normalized = validate_config(config)
    if expected_revision is not None and (not isinstance(expected_revision, str)
            or re.fullmatch(r"[0-9a-f]{64}", expected_revision) is None):
        raise PlanError("计划版本标识无效，请重新打开计划。")
    temporary = None
    try:
        base = _base(base)
        path = base / FILENAME
        raw = (json.dumps(normalized, ensure_ascii=True, indent=2) + "\n").encode("utf-8")
        if len(raw) > MAX_FILE_BYTES:
            raise PlanError("计划内容过大，未保存。")
        with _guard(base):
            before = _raw(path)
            actual = _decode(before)
            if actual["revision"] != expected_revision:
                raise PlanConflict()
            temporary = base / (".automation-plan-" + uuid.uuid4().hex + ".tmp")
            descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            _base(base)
            if _raw(path) != before:
                raise PlanConflict()
            os.replace(temporary, path)
            temporary = None
            return {"config": normalized, "revision": hashlib.sha256(raw).hexdigest()}
    except PlanError:
        raise
    except (OSError, ValueError, TypeError, RuntimeError):
        raise PlanError(_WRITE_ERROR) from None
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
