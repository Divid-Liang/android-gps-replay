"""One-shot, idle-only code maintenance. Never schedules or runs exercise jobs."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import time
import uuid

import manager_tasks
import provision_extra_instances as provision


BASE = Path(__file__).resolve().parent
REQUEST = "popup-update-request.json"
MAX_BYTES = 1048576
MAX_WAIT_SECONDS = 7200
_MESSAGES = {
    "pending": "代码维护等待各实例当前任务结束；未操作账号、设备或运动。",
    "completed": "已在实例空闲时完成本次代码同步及离线校验。",
    "review_required": "维护源代码已变化，已停止自动同步，请重新核对。",
    "expired": "等待空闲已到时限，本次维护结束；现有任务保持。",
    "failed": "代码维护未完成，请查看已有本机维护记录；未关闭设备或任务。",
}
_FIELDS = {"schema", "request_id", "requested_at", "expires_at", "sources_sha256", "status", "message",
           "worker_pid", "worker_created", "updated_at", "changed_instances", "changed_files", "verified_instances"}


class MaintenanceError(ValueError):
    def __init__(self, message="本次维护请求暂不可用，请保留现有文件并检查。"):
        super().__init__(message)


def _link(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _base(value):
    path = Path(os.path.abspath(value))
    expected = Path(os.path.abspath(BASE))
    if (path != expected or Path(os.path.abspath(provision.BASE)) != expected
            or path.resolve(strict=True) != path or not path.is_dir()):
        raise MaintenanceError()
    if any(_link(parent.lstat()) for parent in (path, *path.parents)):
        raise MaintenanceError()
    return path


def _path(base, *, create=False):
    cache = base / "setup-cache"
    if create:
        cache.mkdir(exist_ok=True)
    if not cache.is_dir() or _link(cache.lstat()) or cache.resolve() != cache.absolute():
        raise MaintenanceError()
    return cache / REQUEST


def _identity(info):
    birth = getattr(info, "st_birthtime_ns", info.st_ctime_ns) if os.name == "nt" else info.st_ctime_ns
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, birth


def _read(path):
    try:
        before = path.lstat()
    except FileNotFoundError:
        return None, None
    if _link(before) or not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= MAX_BYTES:
        raise MaintenanceError()
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "rb") as stream:
        if _identity(os.fstat(stream.fileno())) != _identity(before):
            raise MaintenanceError()
        raw = stream.read(MAX_BYTES + 1)
        if _identity(os.fstat(stream.fileno())) != _identity(before):
            raise MaintenanceError()
    if len(raw) > MAX_BYTES or _identity(path.lstat()) != _identity(before):
        raise MaintenanceError()
    def pairs(rows):
        result = {}
        for key, value in rows:
            if key in result:
                raise MaintenanceError()
            result[key] = value
        return result
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs)
        _validate(value)
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise MaintenanceError() from None
    return value, raw


def _validate(value):
    if (not isinstance(value, dict) or set(value) != _FIELDS or type(value["schema"]) is not int
            or value["schema"] != 1 or not isinstance(value["request_id"], str)
            or re.fullmatch(r"[0-9a-f]{32}", value["request_id"]) is None
            or value["status"] not in _MESSAGES or value["message"] != _MESSAGES[value["status"]]):
        raise MaintenanceError()
    for field in ("requested_at", "expires_at", "updated_at"):
        if type(value[field]) not in (int, float) or not math.isfinite(value[field]) or value[field] <= 0:
            raise MaintenanceError()
    if abs(value["expires_at"] - value["requested_at"] - MAX_WAIT_SECONDS) > .001:
        raise MaintenanceError()
    sources = value["sources_sha256"]
    allowed = set(provision.SCRIPTS + provision.ASSETS) | {"__deployer__", "__maintenance__"}
    if (not isinstance(sources, dict) or set(sources) != allowed
            or any(not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None for digest in sources.values())):
        raise MaintenanceError()
    pid, created = value["worker_pid"], value["worker_created"]
    if (pid is None) != (created is None):
        raise MaintenanceError()
    if pid is not None and (type(pid) is not int or not 0 < pid <= 0xffffffff or not isinstance(created, str)
                            or re.fullmatch(r"[0-9a-f]{16}", created) is None or created == "0" * 16):
        raise MaintenanceError()
    if type(value["changed_files"]) is not int or not 0 <= value["changed_files"] <= 10000:
        raise MaintenanceError()
    if (not isinstance(value["changed_instances"], list) or len(value["changed_instances"]) > 19
            or any(not isinstance(item, str) or re.fullmatch(r"[0-9]{2}", item) is None
                   or not 2 <= int(item) <= 20 for item in value["changed_instances"])):
        raise MaintenanceError()
    if not isinstance(value["verified_instances"], list) or len(value["verified_instances"]) > 19:
        raise MaintenanceError()
    for row in value["verified_instances"]:
        if (not isinstance(row, dict) or set(row) != {"id", "verified_files"}
                or not isinstance(row["id"], str) or re.fullmatch(r"[0-9]{2}", row["id"]) is None
                or not 2 <= int(row["id"]) <= 20 or type(row["verified_files"]) is not int
                or not 1 <= row["verified_files"] <= 1000):
            raise MaintenanceError()


def _code_digest(path):
    path = Path(path).absolute()
    before = path.lstat()
    if (_link(before) or not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= MAX_BYTES
            or path.resolve(strict=True) != path):
        raise MaintenanceError()
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "rb") as stream:
        if _identity(os.fstat(stream.fileno())) != _identity(before):
            raise MaintenanceError()
        raw = stream.read(MAX_BYTES + 1)
        if _identity(os.fstat(stream.fileno())) != _identity(before):
            raise MaintenanceError()
    if len(raw) > MAX_BYTES or _identity(path.lstat()) != _identity(before):
        raise MaintenanceError()
    return hashlib.sha256(raw).hexdigest()


def _pins(sources):
    result = {name: hashlib.sha256(raw).hexdigest() for name, raw in sources.items()}
    result["__deployer__"] = _code_digest(provision.__file__)
    result["__maintenance__"] = _code_digest(__file__)
    return result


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
        handle = kernel.CreateMutexW(None, False, "Local\\CodexDeferredPopupCodeUpdate_" + digest)
        if not handle:
            raise MaintenanceError()
        acquired = False
        try:
            acquired = kernel.WaitForSingleObject(handle, 0) in (0, 128)
            if not acquired:
                raise MaintenanceError("本次维护已有后台进程处理，请等待原维护结束。")
            yield
        finally:
            if acquired:
                kernel.ReleaseMutex(handle)
            kernel.CloseHandle(handle)
        return
    import fcntl
    path = _path(base).with_name(".popup-update.guard")
    if path.exists() and _link(path.lstat()):
        raise MaintenanceError()
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MaintenanceError("本次维护已有后台进程处理，请等待原维护结束。") from None
        yield
    finally:
        os.close(descriptor)


def _write(path, value, expected):
    _validate(value)
    if _read(path)[1] != expected:
        raise MaintenanceError("维护记录已变化，已停止本次写入。")
    raw = (json.dumps(value, ensure_ascii=True, sort_keys=True, indent=2) + "\n").encode("utf-8")
    temporary = path.with_name(".popup-update-" + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if _read(path)[1] != expected:
            raise MaintenanceError("维护记录已变化，已停止本次写入。")
        os.replace(temporary, path)
        return raw
    finally:
        temporary.unlink(missing_ok=True)


def create_request(base):
    """Create only a pinned maintenance request; no worker or task is started."""
    base = _base(base)
    path = _path(base, create=True)
    with _guard(base):
        sources = provision.read_sources()
        pins = _pins(sources)
        old, raw = _read(path)
        if old is not None:
            if old["status"] == "pending" or old["sources_sha256"] == pins:
                return path
            archive = path.parent / "popup-update-history"
            archive.mkdir(exist_ok=True)
            if _link(archive.lstat()) or archive.resolve() != archive.absolute():
                raise MaintenanceError()
            with (archive / ("request-" + uuid.uuid4().hex + ".json")).open("xb") as stream:
                stream.write(raw)
        now = time.time()
        value = {"schema": 1, "request_id": uuid.uuid4().hex, "requested_at": now,
                 "expires_at": now + MAX_WAIT_SECONDS, "sources_sha256": pins,
                 "status": "pending", "message": _MESSAGES["pending"], "worker_pid": None,
                 "worker_created": None, "updated_at": now, "changed_instances": [],
                 "changed_files": 0, "verified_instances": []}
        _write(path, value, raw)
    return path


def _idle(base):
    registry_path = base / "instances.json"
    if _link(registry_path.lstat()) or registry_path.stat().st_size > MAX_BYTES:
        raise MaintenanceError()
    registry = json.loads(registry_path.read_text(encoding="utf-8-sig"))
    specs = provision.registered_specs(registry)
    for identifier, _avd, _port in specs:
        try:
            provision.require_idle_instance(base / "instances" / identifier)
        except ValueError:
            return False
    return True


def run_request(request_path, *, interval=5, max_wait=MAX_WAIT_SECONDS):
    """Wait once for idle instances and apply only the pinned public sources."""
    if (type(interval) not in (int, float) or not math.isfinite(interval) or not 0 <= interval <= 60
            or type(max_wait) not in (int, float) or not math.isfinite(max_wait)
            or not 0 <= max_wait <= MAX_WAIT_SECONDS):
        raise MaintenanceError()
    base = _base(BASE)
    path = _path(base)
    if Path(os.path.abspath(request_path)) != path:
        raise MaintenanceError()
    with _guard(base):
        value, raw = _read(path)
        if value is None:
            raise MaintenanceError()
        if value["status"] != "pending":
            return value
        old_pid = value["worker_pid"]
        if old_pid is not None and old_pid != os.getpid():
            actual = manager_tasks.process_identity(old_pid)
            actual_created = actual.get("created")
            complete_identity = (isinstance(actual_created, str)
                                 and re.fullmatch(r"[0-9a-f]{16}", actual_created) is not None
                                 and actual_created != "0" * 16)
            if (actual.get("state") not in {"alive", "exited"}
                    or (actual.get("state") == "alive"
                        and (not complete_identity or actual_created == value["worker_created"]))):
                raise MaintenanceError("原维护进程尚未确认退出，请等待，不重复启动。")
        identity = manager_tasks.process_identity(os.getpid())
        created = identity.get("created")
        if (identity.get("state") != "alive" or not isinstance(created, str)
                or re.fullmatch(r"[0-9a-f]{16}", created) is None or created == "0" * 16):
            raise MaintenanceError()
        value.update(worker_pid=os.getpid(), worker_created=created, updated_at=time.time())
        raw = _write(path, value, raw)
        started = time.monotonic()

        def finish(status):
            nonlocal raw
            value.update(status=status, message=_MESSAGES[status], updated_at=time.time())
            raw = _write(path, value, raw)
            return dict(value)

        while True:
            try:
                if time.time() >= value["expires_at"] or time.monotonic() - started >= max_wait:
                    return finish("expired")
                sources = provision.read_sources()
                if _pins(sources) != value["sources_sha256"]:
                    return finish("review_required")
                if not _idle(base):
                    time.sleep(interval)
                    continue
                plan = provision.build_code_upgrade(sources)
                if _pins(provision.read_sources()) != value["sources_sha256"]:
                    return finish("review_required")
                provision.apply_code_upgrade(plan)
                value.update(changed_instances=list(plan["changed_instances"]), changed_files=len(plan["writes"]))
                if _pins(provision.read_sources()) != value["sources_sha256"]:
                    return finish("review_required")
                verified = provision.build_provision(verify_only=True)
                value["verified_instances"] = [{"id": row["id"], "verified_files": row["verified_files"]}
                                                for row in verified["plans"]]
                return finish("completed")
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                return finish("failed")


def main(argv=None):
    parser = argparse.ArgumentParser(description="仅在实例空闲时执行一次已固定代码维护；不运行运动任务。")
    parser.add_argument("--request", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        value = run_request(args.request)
        print(json.dumps({key: value[key] for key in ("status", "message", "worker_pid", "worker_created", "changed_files")}, ensure_ascii=True))
        return 0 if value["status"] == "completed" else 1
    except (MaintenanceError, OSError, ValueError, TypeError):
        print(json.dumps({"status": "failed", "message": _MESSAGES["failed"]}, ensure_ascii=True))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
