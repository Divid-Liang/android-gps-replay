"""Export a small, allowlisted local diagnostic snapshot without device access.

This module never imports the manager, invokes Android tools, reads credentials,
opens screenshots/UI dumps/logs, or reads workout/account result files. Stored
health and test reports are historical observations, not a fresh device check or
proof about a platform's detection rules.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
import stat
from typing import Iterable


BASE = Path(__file__).resolve().parent
MAX_JSON_BYTES = 128 * 1024
MAX_INSTANCES = 20
HEALTH_FRESH_SECONDS = 35
HEALTH_CODES = frozenset({
    "ok", "connected", "unauthorized", "reconnecting", "not_connected",
    "probe_failed", "transport_unavailable", "identity_unavailable",
    "wrong_device", "booting", "boot_timeout", "connection_timeout",
    "adb_unavailable", "permission_denied", "invalid_configuration",
})
REPORTS = (
    ("connection_tests", "android-connection-verification.json"),
    ("manager_tests", "manager-comprehensive-verification.json"),
)


class DiagnosticsError(RuntimeError):
    """A fixed, non-sensitive explanation safe to display in the manager."""


def _reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & 0x400)


def _no_links(path: Path, *, allow_missing: bool = False) -> None:
    """Reject symlinks and Windows junctions in every existing path component."""
    for component in (*reversed(path.parents), path):
        try:
            info = component.lstat()
        except FileNotFoundError:
            if allow_missing:
                continue
            raise
        if _reparse(info):
            raise DiagnosticsError("unsafe_path")


def _local_path(path, *, allow_missing: bool = False) -> Path:
    target = Path(path)
    if not target.is_absolute() or ".." in target.parts:
        raise DiagnosticsError("unsafe_path")
    target = Path(os.path.abspath(target))
    # UNC/network locations must not turn a local diagnostic into a network read.
    if str(target).startswith(("\\\\", "//")):
        raise DiagnosticsError("unsafe_path")
    _no_links(target, allow_missing=allow_missing)
    return target


def _within_base(path, *, allow_missing: bool = False) -> Path:
    root = _local_path(BASE)
    target = _local_path(path, allow_missing=allow_missing)
    try:
        relative = target.relative_to(root)
    except ValueError:
        raise DiagnosticsError("unsafe_path") from None
    if any(part.casefold() == ".private" for part in relative.parts):
        raise DiagnosticsError("unsafe_path")
    return target


def _read_json(path: Path) -> tuple[str, dict | None]:
    """Read only a bounded regular file, checking identity around the open."""
    descriptor = None
    try:
        path = _within_base(path)
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            return "unsafe_path", None
        if before.st_size > MAX_JSON_BYTES:
            return "too_large", None
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        opened = os.fstat(descriptor)
        after = path.lstat()
        if (_reparse(after) or not stat.S_ISREG(opened.st_mode)
                or not os.path.samestat(before, opened)
                or not os.path.samestat(opened, after)):
            return "unsafe_path", None
        if opened.st_size > MAX_JSON_BYTES:
            return "too_large", None
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = None
            contents = stream.read(MAX_JSON_BYTES + 1)
        if len(contents) > MAX_JSON_BYTES:
            return "too_large", None
        value = json.loads(contents.decode("utf-8-sig"))
        return ("read", value) if isinstance(value, dict) else ("invalid_json", None)
    except FileNotFoundError:
        return "missing", None
    except DiagnosticsError:
        return "unsafe_path", None
    except (UnicodeError, ValueError, RecursionError):
        return "invalid_json", None
    except (OSError, TypeError):
        return "unreadable", None
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _timestamp(value) -> datetime | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(timezone.utc) if stamp.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _health(directory: Path, serial: str, now: datetime) -> dict:
    status, payload = _read_json(directory / "setup-cache" / "device-health.json")
    result = {"record_state": status, "code": "unknown", "checked_at": None,
              "age_seconds": None, "freshness": "unknown"}
    if payload is None:
        return result
    if payload.get("serial") != serial:
        result["record_state"] = "identity_mismatch"
        return result
    code = payload.get("code")
    if isinstance(code, str) and code in HEALTH_CODES:
        result["code"] = code
    checked = _timestamp(payload.get("checked_at"))
    if checked is not None:
        age = int((now - checked).total_seconds())
        result["checked_at"] = checked.isoformat(timespec="seconds")
        result["age_seconds"] = max(0, age)
        result["freshness"] = ("future_timestamp" if age < -5 else
                               "recent" if age < HEALTH_FRESH_SECONDS else "stale")
    return result


def _sdk(directory: Path) -> dict:
    status, payload = _read_json(directory / "local_setup.json")
    result = {"configuration_state": status, "sdk_directory_exists": None,
              "adb_file_exists": None, "emulator_file_exists": None}
    if payload is None:
        return result
    configured = payload.get("sdk_root")
    if not isinstance(configured, str) or not 1 <= len(configured) <= 4096:
        result["configuration_state"] = "invalid_configuration"
        return result
    try:
        sdk = _local_path(Path(os.path.expandvars(configured)).expanduser(), allow_missing=True)
        suffix = ".exe" if os.name == "nt" else ""
        adb = _local_path(sdk / "platform-tools" / ("adb" + suffix), allow_missing=True)
        emulator = _local_path(sdk / "emulator" / ("emulator" + suffix), allow_missing=True)
        result.update(sdk_directory_exists=sdk.is_dir(), adb_file_exists=adb.is_file(),
                      emulator_file_exists=emulator.is_file())
    except (OSError, ValueError, TypeError, RuntimeError, DiagnosticsError):
        result["configuration_state"] = "unsafe_or_unavailable"
    return result


def _lock_presence(directory: Path) -> dict:
    result = {"presence_does_not_prove_running": True}
    for key, name in (("oneclick", "oneclick-run.lock"), ("campus", "campus-replay.lock"),
                      ("login", "login.lock")):
        try:
            path = _within_base(directory / name, allow_missing=True)
            result[key] = "present" if path.exists() else "absent"
        except (OSError, ValueError, TypeError, DiagnosticsError):
            result[key] = "unavailable"
    return result


def _stored_checks(directory: Path) -> list[dict]:
    result = []
    for kind, name in REPORTS:
        status, payload = _read_json(directory / "setup-cache" / name)
        row = {"kind": kind, "record_state": status, "outcome": "unknown", "tests_run": None}
        if payload is not None:
            tests = payload.get("tests_run")
            if isinstance(tests, int) and not isinstance(tests, bool) and 0 <= tests <= 100000:
                row["tests_run"] = tests
            passed = payload.get("passed")
            if passed is True:
                row["outcome"] = "recorded_pass"
            elif passed is False:
                row["outcome"] = "recorded_failure"
        result.append(row)
    return result


def _instance_snapshot(instance, now: datetime, seen: set[str]) -> dict:
    row = {"identifier": None, "serial": None, "expected_avd": None,
           "configuration_state": "invalid_instance"}
    try:
        identifier, serial, avd = instance.identifier, instance.serial, instance.avd_name
        if (not isinstance(identifier, str) or not re.fullmatch(r"[0-9]{2}", identifier)
                or not 1 <= int(identifier) <= MAX_INSTANCES):
            return row
        row["identifier"] = identifier
        expected_serial = f"emulator-{5560 + (int(identifier) - 1) * 2}"
        expected_avd = ("Codex_GPS_Test_API35" if identifier == "01" else
                        f"Codex_GPS_Account{identifier}_API35")
        if serial != expected_serial or avd != expected_avd:
            return row
        row.update(serial=expected_serial, expected_avd=expected_avd)
        if identifier in seen:
            row["configuration_state"] = "duplicate_instance"
            return row
        seen.add(identifier)
        directory = _within_base(instance.directory)
        expected = BASE if identifier == "01" else BASE / "instances" / identifier
        if directory != Path(os.path.abspath(expected)) or not directory.is_dir():
            row["configuration_state"] = "invalid_directory"
            return row
        row.update(configuration_state="valid", connection=_health(directory, serial, now),
                   environment=_sdk(directory), lock_files=_lock_presence(directory),
                   stored_checks=_stored_checks(directory))
        return row
    except (AttributeError, OSError, TypeError, ValueError, RuntimeError, DiagnosticsError):
        row["configuration_state"] = "unavailable"
        return row


def _make_output_directory(output_directory) -> Path:
    target = _within_base(output_directory, allow_missing=True)
    # mkdir is the only directory mutation; validate every component afterward.
    target.mkdir(parents=True, exist_ok=True)
    return _within_base(target)


def export_diagnostics(instances: Iterable, output_directory, *, now: datetime | None = None) -> Path:
    """Atomically export sanitized local metadata, returning its absolute path.

    Instances expose identifier, serial, avd_name and directory attributes. The
    directory must be the canonical directory below this module's BASE. Errors
    reading one instance are classified without copying exception text. Only
    output-directory/write errors raise DiagnosticsError, with fixed messages.
    ``now`` is an aware datetime for reproducible age classification in tests.
    """
    current = datetime.now(timezone.utc) if now is None else now
    if not isinstance(current, datetime) or current.tzinfo is None:
        raise DiagnosticsError("诊断时间必须包含时区。")
    current = current.astimezone(timezone.utc)
    rows, seen = [], set()
    for index, instance in enumerate(instances):
        if index >= MAX_INSTANCES:
            raise DiagnosticsError("诊断实例数量超过本工具的配置上限。")
        rows.append(_instance_snapshot(instance, current, seen))
    payload = {
        "schema": "local-diagnostics-v1", "generated_at": current.isoformat(timespec="seconds"),
        "scope": "local_saved_metadata_only", "live_device_check_performed": False,
        "credentials_read": False, "account_or_workout_actions_performed": False,
        "platform_detection_assessed": False,
        "notes": ["这是本机已有状态的脱敏汇总，没有重新检查模拟器。",
                  "历史连接或测试记录不能证明设备当前在线，也不能证明平台不会检测。",
                  "锁文件仅表示文件存在，不能据此认定正在跑步。",
                  "下一步：在管理器点击检查状态；需要登录或人工验证时由本人处理。"],
        "instances": rows,
    }
    temporary = None
    try:
        directory = _make_output_directory(output_directory)
        token = secrets.token_hex(16)
        stem = "local-diagnostics-" + current.strftime("%Y%m%d-%H%M%S") + "-" + token
        destination = directory / (stem + ".json")
        temporary = directory / ("." + stem + ".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                             | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write((json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        _within_base(directory)
        # Hard-link publication is atomic and fails if the destination exists;
        # unlike replace(), it can never overwrite a pre-existing report/file.
        os.link(temporary, destination)
        temporary.unlink()
        temporary = None
        return destination
    except (OSError, ValueError, TypeError, RuntimeError, DiagnosticsError):
        raise DiagnosticsError("本地诊断导出未完成，请检查导出目录是否可用。") from None
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
