"""Small local pause/resume channel bound to one still-living run process.

No import-time I/O, account access, Android commands or process launching.
The channel requests continuation; only the owning runner may act on it.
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
import uuid

from manager_tasks import process_identity


PAUSE_NAME = "oneclick-pause.json"
REQUEST_NAME = "resume-oneclick-request.json"
MAX_BYTES = 8192
_ERROR = "暂停任务归属尚不能确认；未请求继续，请检查本台原任务。"
_FIELDS = {"schema", "serial", "plan_path", "target_distance_m", "owner_pid", "created", "token", "state"}
_REQUEST_FIELDS = {"pid", "serial", "created", "token"}


class PauseError(ValueError):
    def __init__(self):
        super().__init__(_ERROR)


def _link(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _base(value):
    path = Path(os.path.abspath(value))
    for parent in (path, *path.parents):
        if _link(parent.lstat()):
            raise PauseError()
    if not path.is_dir() or path.resolve(strict=True) != path:
        raise PauseError()
    return path


def _fingerprint(info):
    birth = getattr(info, "st_birthtime_ns", info.st_ctime_ns) if os.name == "nt" else info.st_ctime_ns
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, birth, getattr(info, "st_file_attributes", 0))


def _regular(info):
    return stat.S_ISREG(info.st_mode) and not _link(info) and 0 < info.st_size <= MAX_BYTES


def _bytes(path):
    try:
        before = path.lstat()
    except FileNotFoundError:
        return None
    if not _regular(before):
        raise PauseError()
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "rb") as stream:
        if _fingerprint(os.fstat(stream.fileno())) != _fingerprint(before):
            raise PauseError()
        raw = stream.read(MAX_BYTES + 1)
        if _fingerprint(os.fstat(stream.fileno())) != _fingerprint(before):
            raise PauseError()
    if len(raw) > MAX_BYTES or _fingerprint(path.lstat()) != _fingerprint(before):
        raise PauseError()
    return raw


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise PauseError()
        result[key] = value
    return result


def _json(path):
    raw = _bytes(path)
    return (None, None) if raw is None else (json.loads(raw.decode("utf-8"), object_pairs_hook=_object), raw)


def _serial(value):
    if not isinstance(value, str) or re.fullmatch(r"emulator-[0-9]{4}", value) is None:
        raise PauseError()
    number = int(value.split("-", 1)[1])
    if not 5560 <= number <= 5598 or number % 2:
        raise PauseError()


def _created(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{16}", value) is not None and value != "0" * 16


def _plan(base, value):
    if not isinstance(value, str) or not value or len(value) > 4096:
        raise PauseError()
    path = Path(value)
    if not path.is_absolute() or not path.is_relative_to(base) or path == base:
        raise PauseError()
    for parent in (path, *path.parents):
        if _link(parent.lstat()):
            raise PauseError()
        if parent == base:
            break
    if path.resolve(strict=True) != path or not path.is_file():
        raise PauseError()
    return str(path)


def _ticket(base, value):
    if not isinstance(value, dict) or set(value) != _FIELDS:
        raise PauseError()
    _serial(value["serial"])
    if (type(value["schema"]) is not int or value["schema"] != 1
            or type(value["target_distance_m"]) is not int or value["target_distance_m"] not in (2000, 3000, 4000, 5000, 6000)
            or type(value["owner_pid"]) is not int or not 0 < value["owner_pid"] <= 0xffffffff
            or not _created(value["created"]) or not isinstance(value["token"], str)
            or re.fullmatch(r"[0-9a-f]{32}", value["token"]) is None
            or value["state"] not in ("paused", "resuming", "closed")):
        raise PauseError()
    _plan(base, value["plan_path"])
    return value


def _request(ticket):
    return {"pid": ticket["owner_pid"], "serial": ticket["serial"],
            "created": ticket["created"], "token": ticket["token"]}


def _owner(base, ticket, *, current=False):
    if current and ticket["owner_pid"] != os.getpid():
        raise PauseError()
    expected = {"state": "alive", "created": ticket["created"]}
    if process_identity(ticket["owner_pid"]) != expected:
        raise PauseError()
    lock = _bytes(base / "oneclick-run.lock")
    if lock is None or lock != str(ticket["owner_pid"]).encode("ascii"):
        raise PauseError()


@contextmanager
def _guard(base):
    digest = hashlib.sha256(os.path.normcase(str(base)).encode("utf-8")).hexdigest()
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        kernel.CreateMutexW.restype = ctypes.c_void_p
        kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel.ReleaseMutex.argtypes = [ctypes.c_void_p]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel.CreateMutexW(None, False, "Local\\CodexRunPause_" + digest)
        if not handle:
            raise PauseError()
        owned = False
        try:
            owned = kernel.WaitForSingleObject(handle, 1000) in (0, 128)
            if not owned:
                raise PauseError()
            yield
        finally:
            if owned:
                kernel.ReleaseMutex(handle)
            kernel.CloseHandle(handle)
    else:
        import fcntl
        path = base / ".pause-channel.guard"
        if path.exists() and _link(path.lstat()):
            raise PauseError()
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)


def _write(path, payload, before):
    if _bytes(path) != before:
        raise PauseError()
    temporary = path.with_name(".pause-" + uuid.uuid4().hex + ".tmp")
    raw = (json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")
    try:
        with temporary.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if _bytes(path) != before:
            raise PauseError()
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _archive_exited(base, old, raw, current):
    """Keep an exited predecessor's bytes before the new owner replaces it."""
    if old["serial"] != current["serial"] or process_identity(old["owner_pid"]).get("state") != "exited":
        raise PauseError()
    request_path = base / REQUEST_NAME
    request, request_raw = _json(request_path)
    if request is not None and (type(request) is not dict or set(request) != _REQUEST_FIELDS or request != _request(old)):
        raise PauseError()

    def unchanged():
        _owner(base, current, current=True)
        if (process_identity(old["owner_pid"]).get("state") != "exited"
                or _bytes(base / PAUSE_NAME) != raw or _bytes(request_path) != request_raw):
            raise PauseError()

    unchanged()
    parent = base / "setup-cache"
    for directory in (parent, parent / "pause-ticket-history"):
        if directory.exists() and (_link(directory.lstat()) or not directory.is_dir()):
            raise PauseError()
        directory.mkdir(exist_ok=True)
        _base(directory)
    archive = parent / "pause-ticket-history" / ("pause-" + uuid.uuid4().hex)
    archive.mkdir()
    _base(archive)
    with (archive / PAUSE_NAME).open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    if _bytes(archive / PAUSE_NAME) != raw:
        raise PauseError()
    unchanged()
    if request_raw is not None:
        # The UUID directory is newly owned and this destination must be new.
        # Rename preserves bytes even if an outside writer races our last read.
        destination = archive / REQUEST_NAME
        if destination.exists():
            raise PauseError()
        os.rename(request_path, destination)
        if _bytes(destination) != request_raw:
            raise PauseError()
    _owner(base, current, current=True)
    if (process_identity(old["owner_pid"]).get("state") != "exited"
            or _bytes(base / PAUSE_NAME) != raw or _bytes(request_path) is not None):
        raise PauseError()


def publish(base, serial, plan_path, target_m):
    """Publish a pause owned by this still-live process and native run lock."""
    try:
        base = _base(base)
        _serial(serial)
        pid = os.getpid()
        identity = process_identity(pid)
        value = {"schema": 1, "serial": serial, "plan_path": _plan(base, str(plan_path)),
                 "target_distance_m": target_m, "owner_pid": pid,
                 "created": identity.get("created"), "token": uuid.uuid4().hex, "state": "paused"}
        _ticket(base, value)
        _owner(base, value, current=True)
        with _guard(base):
            path = base / PAUSE_NAME
            old, raw = _json(path)
            if old is not None:
                _ticket(base, old)
                if old["serial"] != serial:
                    raise PauseError()
                if old["state"] != "closed":
                    same = all(old[k] == value[k] for k in ("serial", "plan_path", "target_distance_m", "owner_pid", "created"))
                    if same and old["state"] == "paused":
                        _owner(base, old)
                        return dict(old)
                    _archive_exited(base, old, raw, value)
                elif _bytes(base / REQUEST_NAME) is not None:
                    raise PauseError()
            elif _bytes(base / REQUEST_NAME) is not None:
                raise PauseError()
            _owner(base, value, current=True)
            _write(path, value, raw)
        return dict(value)
    except Exception:
        raise PauseError() from None


def inspect(base, serial):
    """Read a public active pause ticket without creating files or requests."""
    try:
        base = _base(base)
        _serial(serial)
        value, _ = _json(base / PAUSE_NAME)
        if value is None:
            return None
        _ticket(base, value)
        if value["serial"] != serial or value["state"] != "paused":
            return None
        _owner(base, value)
        return dict(value)
    except Exception:
        return None


def request_resume(base, serial):
    """Request continuation once; never start or manipulate an application."""
    try:
        base = _base(base)
        _serial(serial)
        with _guard(base):
            value, raw = _json(base / PAUSE_NAME)
            if value is None:
                return {"state": "unavailable", "message": "没有可接续的存活暂停任务；旧记录保持。"}
            _ticket(base, value)
            if value["serial"] != serial or value["state"] != "paused":
                raise PauseError()
            _owner(base, value)
            path = base / REQUEST_NAME
            existing, _ = _json(path)
            wanted = _request(value)
            if existing is not None:
                if type(existing) is not dict or set(existing) != _REQUEST_FIELDS or existing != wanted:
                    raise PauseError()
            else:
                if _bytes(base / PAUSE_NAME) != raw:
                    raise PauseError()
                _owner(base, value)
                with path.open("xb") as stream:
                    stream.write((json.dumps(wanted, separators=(",", ":")) + "\n").encode("ascii"))
                    stream.flush()
                    os.fsync(stream.fileno())
            return {"state": "requested", "message": "已请求继续原任务，正在核对暂停位置；不会新建运动记录。"}
    except Exception:
        return {"state": "attention", "message": _ERROR}


def is_requested(base, ticket):
    """Return whether this exact owner's current paused ticket was requested."""
    try:
        base = _base(base)
        _ticket(base, ticket)
        _owner(base, ticket, current=True)
        saved, _ = _json(base / PAUSE_NAME)
        if saved != ticket or ticket["state"] != "paused":
            raise PauseError()
        value, _ = _json(base / REQUEST_NAME)
        if value is None:
            return False
        if type(value) is not dict or set(value) != _REQUEST_FIELDS or value != _request(ticket):
            raise PauseError()
        return True
    except Exception:
        raise PauseError() from None


def _change_state(base, ticket, state):
    try:
        base = _base(base)
        _ticket(base, ticket)
        _owner(base, ticket, current=True)
        with _guard(base):
            saved, raw = _json(base / PAUSE_NAME)
            if saved is None or any(saved.get(k) != ticket[k] for k in _FIELDS - {"state"}):
                raise PauseError()
            _ticket(base, saved)
            if state == "resuming" and saved["state"] != "paused":
                raise PauseError()
            if state == "resuming":
                request, _ = _json(base / REQUEST_NAME)
                if request != _request(ticket):
                    raise PauseError()
            value = dict(saved, state=state)
            _write(base / PAUSE_NAME, value, raw)
        return value
    except Exception:
        raise PauseError() from None


def mark_resuming(base, ticket):
    return _change_state(base, ticket, "resuming")


def close(base, ticket):
    return _change_state(base, ticket, "closed")


def clear_request(base, ticket):
    """Remove only the exact matching consumed request; foreign bytes remain."""
    try:
        base = _base(base)
        _ticket(base, ticket)
        _owner(base, ticket, current=True)
        with _guard(base):
            path = base / REQUEST_NAME
            value, raw = _json(path)
            if value is None:
                return
            if value != _request(ticket) or _bytes(path) != raw:
                raise PauseError()
            path.unlink()
    except Exception:
        raise PauseError() from None
