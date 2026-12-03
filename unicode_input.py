"""Exact Unicode password input through a pinned local Android helper.

Only the nonsecret helper is copied to Android. Credentials remain in memory
and travel through standard input once; they never become command arguments,
files, clipboard contents, or exception messages. The caller owns the existing
device, application-version, login-layout, and cancellation checks.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import stat
import struct
from typing import Callable
import unicodedata


# Filled with the reviewed helper build's digest before deployment. An unset
# value deliberately prevents using any helper, even a self-consistent manifest.
EXPECTED_DEX_SHA256 = "0a38ddd993c2042a8848d8468e2f311620ede21c21e6e2ed0eea2301437600bd"
_MANIFEST_NAME = "exact-text-manifest.json"
_MAX_PASSWORD_BYTES = 8192
_MAX_DEX_BYTES = 2 * 1024 * 1024
_MAX_MANIFEST_BYTES = 64 * 1024
_MAX_SOURCE_BYTES = 512 * 1024
_HASH = re.compile(r"[0-9a-f]{64}")
_INVALID_INPUT = "登录内容格式不适合自动填写，请本人检查或重新保存。"
_INVALID_HELPER = "Unicode 输入组件尚未通过完整性核验，请更新本工具后重试。"
_UNCONFIRMED_INPUT = "密码填写尚未确认，已停止；请检查当前页面，不会自动重发。"


class InputError(RuntimeError):
    """A fixed nonsensitive error suitable for the existing login UI."""


def validate_password(value: str) -> bytes:
    """Return the exact UTF-8 representation, without strip or normalization."""
    if (not isinstance(value, str) or not value
            or any(unicodedata.category(char) in {"Cc", "Cs"} for char in value)):
        raise InputError(_INVALID_INPUT)
    try:
        encoded = value.encode("utf-8", "strict")
    except UnicodeError:
        raise InputError(_INVALID_INPUT) from None
    if len(encoded) > _MAX_PASSWORD_BYTES:
        raise InputError(_INVALID_INPUT)
    return encoded


def requires_unicode(value: str) -> bool:
    validate_password(value)
    return any(ord(char) > 126 for char in value)


def masked_length(value: str) -> int:
    """Android password masks count UTF-16 code units, including surrogate pairs."""
    validate_password(value)
    return len(value.encode("utf-16-le")) // 2


def _regular_bytes(path: Path, limit: int) -> bytes:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or path.is_symlink()
            or getattr(info, "st_file_attributes", 0) & 0x400
            or not 0 < info.st_size <= limit):
        raise InputError(_INVALID_HELPER)
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise InputError(_INVALID_HELPER)
    return data


def _local_helper(base: Path) -> tuple[Path, str]:
    try:
        root = Path(base)
        cache = root / "setup-cache"
        local = cache / "exact-text.dex"
        manifest = json.loads(_regular_bytes(cache / _MANIFEST_NAME,
                                              _MAX_MANIFEST_BYTES).decode("utf-8-sig"))
        expected = EXPECTED_DEX_SHA256
        if (not isinstance(expected, str) or _HASH.fullmatch(expected) is None
                or not isinstance(manifest, dict)
                or manifest.get("dex_sha256") != expected
                or manifest.get("dex_path") != "setup-cache/exact-text.dex"
                or manifest.get("source_path") != "unicode-input/ExactText.java"
                or not isinstance(manifest.get("source_sha256"), str)
                or _HASH.fullmatch(manifest["source_sha256"]) is None
                or hashlib.sha256(_regular_bytes(root / "unicode-input" / "ExactText.java",
                                                  _MAX_SOURCE_BYTES)).hexdigest()
                   != manifest["source_sha256"]
                or hashlib.sha256(_regular_bytes(local, _MAX_DEX_BYTES)).hexdigest() != expected):
            raise InputError(_INVALID_HELPER)
        return local, expected
    except InputError:
        raise
    except (OSError, ValueError, TypeError, UnicodeError):
        raise InputError(_INVALID_HELPER) from None


def _remote_hash(call: Callable, remote: str) -> str:
    output = call("shell", "sha256sum", remote)
    if not isinstance(output, bytes):
        raise InputError(_INVALID_HELPER)
    match = re.fullmatch(rb"([0-9a-fA-F]{64})[ \t]+\*?"
                         + re.escape(remote.encode("ascii")), output.strip())
    if match is None:
        raise InputError(_INVALID_HELPER)
    return match.group(1).decode("ascii").lower()


def prepare(base: Path, call: Callable) -> str:
    """Verify both copies; install only the pinned nonsecret local helper.

    Only an explicit failed hash command may mean that the remote file is
    absent. Transport/identity failures and uncertain mutations propagate intact.
    No download or retry of a push is attempted here.
    """
    local, expected = _local_helper(base)
    remote = "/data/local/tmp/codex-exact-text-" + expected[:16] + ".dex"
    try:
        existing = _remote_hash(call, remote)
    except InputError:
        raise
    except Exception as exc:
        if getattr(exc, "code", None) != "command_failed":
            raise
        existing = None
    if existing != expected:
        call("push", str(local), remote)
        if _remote_hash(call, remote) != expected:
            raise InputError(_INVALID_HELPER)
    return remote


def fill(base: Path, call: Callable, username: str, value: str, *,
         guard: Callable[[], None] | None = None) -> None:
    """Set one verified focused password field exactly once, without submission."""
    password_bytes = validate_password(value)
    if not isinstance(username, str) or re.fullmatch(r"[0-9]{1,64}", username) is None:
        raise InputError(_INVALID_INPUT)
    username_bytes = username.encode("ascii")
    payload = (b"TXT1" + struct.pack(">I", len(username_bytes)) + username_bytes
               + struct.pack(">I", len(password_bytes)) + password_bytes)
    remote = prepare(base, call)
    if guard is not None:
        guard()
    # Do not catch, retry, or echo a failed write. The shared transport already
    # distinguishes operation_uncertain and removes command/output diagnostics.
    response = call("shell", "-T", "env", "CLASSPATH=" + remote,
                    "app_process", "/system/bin", "ExactText",
                    stdin=payload, timeout=20)
    if not isinstance(response, bytes) or response.strip() != b"TXT_OK":
        raise InputError(_UNCONFIRMED_INPUT)
