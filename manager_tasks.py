"""Bounded local manager task bookkeeping; never contacts an Android device.

Only process identity and a small public task envelope are persisted. Output
files belong to individual tasks; this module never opens or reads their data.
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import time
import uuid


MAX_RECORD_BYTES = 32768
SCHEMA = 1
_FIELDS = frozenset({"schema", "task_id", "identifier", "serial", "avd_name", "kind",
                     "state", "started", "pid", "created", "previous_signature",
                     "distance_m", "finished_at", "returncode"})
_ERROR = "本地任务状态暂不能确认；为避免重复操作，请稍后重试或查看诊断。"


class TaskStateError(ValueError):
    """A fixed, non-sensitive task ownership error."""

    def __init__(self):
        super().__init__(_ERROR)


@dataclass(frozen=True)
class TaskRecord:
    token: str
    output_path: Path
    started: float
    _directory: Path
    identifier: str
    serial: str
    avd_name: str


def process_identity(pid: int) -> dict:
    """Return Windows process liveness plus its immutable creation FILETIME."""
    if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF or os.name != "nt":
        return {"state": "unknown", "created": None}
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel.WaitForSingleObject.restype = ctypes.c_uint32
    kernel.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.c_void_p] * 4
    kernel.GetProcessTimes.restype = ctypes.c_int
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.CloseHandle.restype = ctypes.c_int
    handle = kernel.OpenProcess(0x00100000 | 0x1000, False, pid)
    if not handle:
        return {"state": "exited" if ctypes.get_last_error() == 87 else "unknown", "created": None}
    try:
        wait = kernel.WaitForSingleObject(handle, 0)
        if wait == 0:
            return {"state": "exited", "created": None}
        if wait != 258:
            return {"state": "unknown", "created": None}
        created, exited, kernel_time, user_time = (ctypes.c_uint64() for _ in range(4))
        if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                      ctypes.byref(kernel_time), ctypes.byref(user_time)):
            return {"state": "unknown", "created": None}
        second_wait = kernel.WaitForSingleObject(handle, 0)
        if second_wait == 0:
            return {"state": "exited", "created": None}
        if second_wait != 258:
            return {"state": "unknown", "created": None}
        if not created.value:
            return {"state": "unknown", "created": None}
        return {"state": "alive", "created": f"{created.value:016x}"}
    finally:
        kernel.CloseHandle(handle)


def _identity(instance):
    directory = Path(instance._directory if isinstance(instance, TaskRecord) else instance.directory)
    values = (instance.identifier, instance.serial, instance.avd_name)
    if any(not isinstance(value, str) or not value or len(value) > 200
           or any(ord(char) < 32 for char in value) for value in values):
        raise TaskStateError()
    return directory, values


def _paths(instance):
    directory, identity = _identity(instance)
    cache = directory / "setup-cache"
    if (any(_link_like(item) for item in (directory, *directory.parents)) or _link_like(cache)
            or (cache.exists() and not cache.is_dir())):
        raise TaskStateError()
    return directory, cache, cache / "manager-task.json", identity


def _link_like(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _valid_time(value, now):
    return (type(value) in (int, float) and math.isfinite(value)
            and 946684800 <= value <= now + 300)


def _validate(payload, identity):
    now = time.time()
    if not isinstance(payload, dict) or set(payload) != _FIELDS:
        raise TaskStateError()
    if (type(payload["schema"]) is not int or payload["schema"] != SCHEMA
            or tuple(payload.get(key) for key in ("identifier", "serial", "avd_name")) != identity
            or not isinstance(payload["task_id"], str)
            or re.fullmatch(r"[0-9a-f]{32}", payload["task_id"]) is None
            or not isinstance(payload["kind"], str)
            or re.fullmatch(r"[a-z][a-z0-9_]{0,31}", payload["kind"]) is None
            or not _valid_time(payload["started"], now)):
        raise TaskStateError()
    previous = payload["previous_signature"]
    distance = payload["distance_m"]
    if ((previous is not None and (not isinstance(previous, str)
                                   or re.fullmatch(r"[0-9a-f]{64}", previous) is None))
            or (distance is not None and (type(distance) is not int or not 0 < distance <= 1000000))):
        raise TaskStateError()
    pair_empty = payload["pid"] is None and payload["created"] is None
    pair_valid = (type(payload["pid"]) is int and 0 < payload["pid"] <= 0xFFFFFFFF
                  and isinstance(payload["created"], str)
                  and re.fullmatch(r"[0-9a-f]{16}", payload["created"]) is not None
                  and payload["created"] != "0000000000000000")
    state = payload["state"]
    if state == "launching":
        valid = pair_empty and payload["finished_at"] is None and payload["returncode"] is None
    elif state == "running":
        valid = pair_valid and payload["finished_at"] is None and payload["returncode"] is None
    elif state == "finished":
        valid = ((pair_empty or pair_valid) and type(payload["returncode"]) is int
                 and _valid_time(payload["finished_at"], now)
                 and payload["finished_at"] >= payload["started"])
    else:
        valid = False
    if not valid:
        raise TaskStateError()
    return payload


def _read(instance):
    _, _, path, identity = _paths(instance)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None, None
    if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or not 0 < info.st_size <= MAX_RECORD_BYTES):
        raise TaskStateError()
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    with os.fdopen(descriptor, "rb") as stream:
        actual = os.fstat(stream.fileno())
        if ((actual.st_dev, actual.st_ino) != (info.st_dev, info.st_ino)
                or not stat.S_ISREG(actual.st_mode) or getattr(actual, "st_file_attributes", 0) & 0x400
                or actual.st_size > MAX_RECORD_BYTES):
            raise TaskStateError()
        raw = stream.read(MAX_RECORD_BYTES + 1)
    if len(raw) > MAX_RECORD_BYTES:
        raise TaskStateError()
    return _validate(json.loads(raw.decode("utf-8")), identity), hashlib.sha256(raw).hexdigest()


def _snapshot(payload, signature):
    if payload is None:
        return {"blocked": False, "state": "none", "message": "本机尚无管理器任务记录。",
                "task_id": None, "token": None, "signature": None}
    result = {key: payload[key] for key in ("kind", "task_id", "started", "finished_at",
                                          "returncode", "previous_signature", "distance_m")}
    result.update(token=payload["task_id"], signature=signature)
    state = payload["state"]
    if state == "finished":
        result.update(blocked=False, state="finished", message="上次本地任务已结束；历史状态不代表平台成绩。")
    elif state == "launching":
        result.update(blocked=True, state="unknown", message="上次启动状态尚未确认；为避免重复操作，暂不启动新任务。")
    else:
        try:
            actual = process_identity(payload["pid"])
        except Exception:
            actual = {"state": "unknown"}
        actual_created = actual.get("created")
        actual_identity_valid = (isinstance(actual_created, str)
                                 and re.fullmatch(r"[0-9a-f]{16}", actual_created) is not None
                                 and actual_created != "0000000000000000")
        if actual.get("state") == "exited" or (actual.get("state") == "alive"
                                                 and actual_identity_valid
                                                 and actual_created != payload["created"]):
            result.update(blocked=False, state="exited", message="上次任务进程已退出；最终结果尚需核对。")
        elif actual.get("state") == "alive" and actual_identity_valid and actual_created == payload["created"]:
            result.update(blocked=True, state="alive", message="本地任务仍在后台运行；已阻止重复启动。")
        else:
            result.update(blocked=True, state="unknown", message=_ERROR)
    return result


def inspect(instance) -> dict:
    """Quick passive snapshot. It neither locks for writing nor repairs files."""
    try:
        return _snapshot(*_read(instance))
    except Exception:
        return {"blocked": True, "state": "unknown", "message": _ERROR,
                "task_id": None, "token": None, "signature": None}


@contextmanager
def _mutation_guard(instance):
    _, cache, path, _ = _paths(instance)
    cache.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        import fcntl
        guard = cache / ".manager-task.guard"
        if guard.is_symlink():
            raise TaskStateError()
        descriptor = os.open(guard, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            deadline = time.monotonic() + 2
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TaskStateError() from None
                    time.sleep(.02)
            yield
        finally:
            os.close(descriptor)
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel.WaitForSingleObject.restype = ctypes.c_uint32
    kernel.ReleaseMutex.argtypes = [ctypes.c_void_p]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    digest = hashlib.sha256(os.path.normcase(str(path.resolve())).encode("utf-8")).hexdigest()
    handle = kernel.CreateMutexW(None, False, "Local\\CodexManagerTask_" + digest)
    if not handle:
        raise TaskStateError()
    owned = False
    try:
        if kernel.WaitForSingleObject(handle, 2000) not in (0, 128):
            raise TaskStateError()
        owned = True
        yield
    finally:
        if owned:
            kernel.ReleaseMutex(handle)
        kernel.CloseHandle(handle)


def _write(instance, payload, *, expected_token):
    _, cache, path, identity = _paths(instance)
    _validate(payload, identity)
    existing, _ = _read(instance)
    if (existing["task_id"] if existing is not None else None) != expected_token:
        raise TaskStateError()
    raw = (json.dumps(payload, ensure_ascii=True, sort_keys=True) + "\n").encode("utf-8")
    if len(raw) > MAX_RECORD_BYTES:
        raise TaskStateError()
    temporary = cache / (".manager-task-" + uuid.uuid4().hex + ".tmp")
    descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def begin(instance, *, kind: str, previous_signature=None, distance_m=None) -> TaskRecord:
    try:
        with _mutation_guard(instance):
            old, signature = _read(instance)
            if _snapshot(old, signature)["blocked"]:
                raise TaskStateError()
            directory, cache, _, identity = _paths(instance)
            token = uuid.uuid4().hex
            started = time.time()
            payload = dict(schema=SCHEMA, task_id=token, identifier=identity[0], serial=identity[1],
                           avd_name=identity[2], kind=kind, state="launching", started=started,
                           pid=None, created=None, previous_signature=previous_signature,
                           distance_m=distance_m, finished_at=None, returncode=None)
            _validate(payload, identity)
            outputs = cache / "manager-tasks"
            if _link_like(outputs) or (outputs.exists() and not outputs.is_dir()):
                raise TaskStateError()
            outputs.mkdir(exist_ok=True)
            task_directory = outputs / token
            task_directory.mkdir(exist_ok=False)
            _write(instance, payload, expected_token=old["task_id"] if old else None)
            return TaskRecord(token, task_directory / "output.log", started, directory, *identity)
    except Exception:
        raise TaskStateError() from None


def _owned(task):
    if not isinstance(task, TaskRecord):
        raise TaskStateError()
    payload, _ = _read(task)
    if payload is None or payload["task_id"] != task.token or payload["started"] != task.started:
        raise TaskStateError()
    return payload


def bind(task: TaskRecord, pid: int):
    try:
        with _mutation_guard(task):
            payload = _owned(task)
            if payload["state"] != "launching" or type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
                raise TaskStateError()
            actual = process_identity(pid)
            if actual.get("state") != "alive":
                raise TaskStateError()
            payload.update(state="running", pid=pid, created=actual.get("created"))
            _write(task, payload, expected_token=task.token)
    except Exception:
        raise TaskStateError() from None


def finish(task: TaskRecord, returncode: int):
    try:
        if type(returncode) is not int:
            raise TaskStateError()
        with _mutation_guard(task):
            payload = _owned(task)
            if payload["state"] not in {"launching", "running"}:
                raise TaskStateError()
            payload.update(state="finished", returncode=returncode, finished_at=time.time())
            _write(task, payload, expected_token=task.token)
    except Exception:
        raise TaskStateError() from None


def abandon_before_spawn(task: TaskRecord):
    """Release only a known Popen failure; never call after a child was created."""
    try:
        with _mutation_guard(task):
            payload = _owned(task)
            if payload["state"] != "launching":
                raise TaskStateError()
            payload.update(state="finished", returncode=-1, finished_at=time.time())
            _write(task, payload, expected_token=task.token)
    except Exception:
        raise TaskStateError() from None
