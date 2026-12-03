"""Explicit local recovery of strictly identified, exited task markers.

Import and snapshot are read-only. Recovery never contacts Android, reads login
credentials, edits manager task records, or restarts a task. Unknown markers
are preserved. Successfully recovered marker bytes remain in a unique archive.
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat
import uuid

import manager_tasks


MARKER_NAMES = ("oneclick-run.lock", "campus-replay.lock", "login.lock")
MAX_MARKER_BYTES = 4096
_MESSAGES = {
    "clear": "本机未检测到任务标记；未启动或重发任何任务。",
    "ready": "已确认旧标记对应进程全部退出，可恢复操作；历史结果仍需核对。",
    "active": "本台仍有活动任务，已保留全部任务标记；可查看模拟器或刷新状态。",
    "blocked": "本地管理任务尚未确认结束，已保留全部标记；请稍后复查。",
    "unknown": "任务标记格式或进程状态尚不能确认，已保留全部标记；请查看本机诊断。",
    "changed": "检查期间本机任务状态发生变化，已停止恢复；请重新检查。",
    "recovered": "已归档确认退出的旧任务标记，可重新检查操作入口；原记录保留，未开始新任务。",
    "partial": "仅部分旧标记已归档，其余标记保留；请重新检查，未重发任何任务。",
    "failed": "恢复检查未完成，任务标记保持；请稍后重试。",
}


class _Uncertain(ValueError):
    pass


@dataclass(frozen=True)
class _Marker:
    path: Path
    raw: bytes
    identity: tuple
    pid: int


def _result(state, *, changed_count=0, marker_count=0):
    return {"state": state, "message": _MESSAGES[state],
            "changed_count": changed_count, "marker_count": marker_count,
            "can_recover": state == "ready"}


def _regular(info):
    return (stat.S_ISREG(info.st_mode)
            and not getattr(info, "st_file_attributes", 0) & 0x400
            and 0 < info.st_size <= MAX_MARKER_BYTES)


def _identity(info):
    # On current Windows Python, lstat may report creation time as st_ctime
    # while fstat reports change time. Birth time is stable across both APIs.
    change_time = (getattr(info, "st_birthtime_ns", info.st_ctime_ns)
                   if os.name == "nt" else info.st_ctime_ns)
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, change_time,
            getattr(info, "st_file_attributes", 0))


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _Uncertain()
        result[key] = value
    return result


def _parse_pid(raw):
    text = raw.decode("ascii")
    if re.fullmatch(r"[1-9][0-9]{0,9}", text):
        pid = int(text)
    else:
        value = json.loads(text, object_pairs_hook=_object)
        if (not isinstance(value, dict) or set(value) != {"pid", "token"}
                or type(value["pid"]) is not int
                or not isinstance(value["token"], str)
                or re.fullmatch(r"[0-9a-f]{32}", value["token"]) is None):
            raise _Uncertain()
        pid = value["pid"]
    if not 0 < pid <= 0xFFFFFFFF:
        raise _Uncertain()
    return pid


def _read_marker(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not _regular(info):
        raise _Uncertain()
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    with os.fdopen(descriptor, "rb") as stream:
        actual = os.fstat(stream.fileno())
        if not _regular(actual) or _identity(actual) != _identity(info):
            raise _Uncertain()
        raw = stream.read(MAX_MARKER_BYTES + 1)
        after = os.fstat(stream.fileno())
    if (len(raw) > MAX_MARKER_BYTES or _identity(after) != _identity(info)
            or _identity(path.lstat()) != _identity(info)):
        raise _Uncertain()
    return _Marker(path, raw, _identity(info), _parse_pid(raw))


def _collect(instance):
    directory, cache, _, _ = manager_tasks._paths(instance)
    return cache, {name: _read_marker(directory / name) for name in MARKER_NAMES}


def _task_snapshot(instance):
    saved = manager_tasks.inspect(instance)
    if (not isinstance(saved, dict) or saved.get("blocked") is not False
            or saved.get("state") not in {"none", "finished", "exited"}):
        return None
    return saved.get("state"), saved.get("signature"), saved.get("token")


def _owner_state(markers):
    uncertain = False
    for marker in markers.values():
        if marker is None:
            continue
        try:
            actual = manager_tasks.process_identity(marker.pid)
        except Exception:
            actual = {}
        if isinstance(actual, dict) and actual.get("state") == "alive":
            return "active"
        if not isinstance(actual, dict) or actual.get("state") != "exited":
            uncertain = True
    return "unknown" if uncertain else "ready"


def _check(instance):
    task_state = _task_snapshot(instance)
    if task_state is None:
        return "blocked", None, {}, None
    cache, markers = _collect(instance)
    state = _owner_state(markers)
    if state == "ready" and not any(markers.values()):
        state = "clear"
    return state, cache, markers, task_state


def snapshot(instance):
    """Inspect only fixed local markers and process identity; never write."""
    try:
        state, _, markers, _ = _check(instance)
        return _result(state, marker_count=sum(item is not None for item in markers.values()))
    except Exception:
        return _result("unknown")


def _directory_safe(path):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & 0x400):
        raise _Uncertain()


def _archive_directory(cache):
    parent = cache / "recovered-task-markers"
    parent.mkdir(mode=0o700, exist_ok=True)
    _directory_safe(parent)
    archive = parent / ("recovery-" + uuid.uuid4().hex)
    archive.mkdir(mode=0o700)
    _directory_safe(parent)
    _directory_safe(archive)
    return archive


def _rename_no_replace(source, destination):
    # Windows os.rename never replaces an existing destination. Linux needs
    # RENAME_NOREPLACE; deliberately fail rather than use replacing rename.
    if os.name == "nt":
        os.rename(source, destination)
        return
    library = ctypes.CDLL(None, use_errno=True)
    rename = getattr(library, "renameat2", None)
    if rename is None:
        raise OSError()
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                       ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1) != 0:
        raise OSError(ctypes.get_errno(), "Local archive rename failed")


def _unchanged(instance, expected, task_state):
    if _task_snapshot(instance) != task_state:
        return False
    _, current = _collect(instance)
    return current == expected and _owner_state(current) == "ready"


def recover(instance):
    """Explicitly archive exited-owner markers without modifying any task.

    All markers must first pass together. Before each move, the entire
    remaining group, each owner, and manager task identity are checked again.
    A concurrent change aborts; already archived bytes stay archived and are
    reported as partial recovery, never as full recovery.
    """
    changed_count = 0
    marker_count = 0
    try:
        with manager_tasks._mutation_guard(instance):
            state, cache, markers, task_state = _check(instance)
            marker_count = sum(item is not None for item in markers.values())
            if state != "ready":
                return _result(state, marker_count=marker_count)
            archive = _archive_directory(cache)
            expected = dict(markers)
            for name in MARKER_NAMES:
                marker = expected[name]
                if marker is None:
                    continue
                if not _unchanged(instance, expected, task_state):
                    return _result("partial" if changed_count else "changed",
                                   changed_count=changed_count, marker_count=marker_count)
                _directory_safe(archive.parent)
                _directory_safe(archive)
                destination = archive / name
                _rename_no_replace(marker.path, destination)
                changed_count += 1
                expected[name] = None
                # A successful move preserves the source file identity and
                # bytes. Creation/ctime can change during a filesystem rename.
                moved = _read_marker(destination)
                if (moved is None or moved.raw != marker.raw or moved.pid != marker.pid
                        or moved.identity[:2] != marker.identity[:2]):
                    return _result("partial", changed_count=changed_count, marker_count=marker_count)
            if not _unchanged(instance, expected, task_state):
                return _result("partial", changed_count=changed_count, marker_count=marker_count)
            return _result("recovered", changed_count=changed_count, marker_count=marker_count)
    except Exception:
        return _result("partial" if changed_count else "failed",
                       changed_count=changed_count, marker_count=marker_count)
