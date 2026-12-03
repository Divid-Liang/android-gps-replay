"""Windows current-user DPAPI credentials with explicit shared-library routing.

Only ciphertext is written to disk.  The normalized instance directory is
additional DPAPI entropy, so copying this file to another instance cannot make
that instance reuse the login. An explicitly initialized shared library keeps
profiles at the root while retaining independently encrypted instance targets.
No Android device or network operation occurs.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from contextlib import contextmanager
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import uuid


_MAGIC = b"LOCAL-LOGIN-DPAPI\x00\x01"
_MAX_USERNAME_BYTES = 2048
_MAX_PASSWORD_BYTES = 8192
_MAX_LABEL_BYTES = 256
_MAX_ACCOUNTS = 64
_MAX_PLAINTEXT_BYTES = 1048576
_MAX_FILE_BYTES = 2097152
_LOGIN_TYPES = frozenset({"sports", "campus", "phone"})
_ERROR = "无法访问本机加密登录资料，请重新保存或清除后重试。"
_REPARSE_POINT = 0x400
_LEGACY_ACCOUNT_ID = "legacy"


class CredentialStoreError(RuntimeError):
    """A deliberately nonsensitive credential-storage failure."""


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _windows() -> None:
    if os.name != "nt":
        raise CredentialStoreError("加密登录资料仅支持 Windows 当前用户。")


def _regular_file(path: Path, *, check_size: bool = True) -> bool:
    """Do not follow links when checking a stored credential file."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
            or info.st_nlink != 1
            or (check_size and not len(_MAGIC) < info.st_size <= _MAX_FILE_BYTES)):
        raise CredentialStoreError(_ERROR)
    return True


def _location(base: Path, *, create: bool = False) -> tuple[Path, bytes]:
    _windows()
    directory = Path(base).resolve(strict=True)
    if not directory.is_dir():
        raise CredentialStoreError(_ERROR)
    private = directory / ".private"
    if create:
        private.mkdir(mode=0o700, exist_ok=True)
    try:
        info = private.lstat()
    except FileNotFoundError:
        info = None
    if info is not None and (
            not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
            or private.resolve(strict=True) != private):
        raise CredentialStoreError(_ERROR)
    normalized = os.path.normcase(os.path.normpath(str(directory)))
    entropy = hashlib.sha256(
        b"android-gps-replay/login-credentials/v1\x00" + normalized.encode("utf-8")
    ).digest()
    return private / "login-credentials.bin", entropy


def _dpapi(payload: bytes, entropy: bytes, *, protect: bool,
           maximum_bytes: int = _MAX_FILE_BYTES) -> bytes:
    """The current user's DPAPI key is used; the UI and machine scope are off."""
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob), wintypes.LPCWSTR, ctypes.POINTER(_DataBlob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.POINTER(_DataBlob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    source_buffer = ctypes.create_string_buffer(payload)
    entropy_buffer = ctypes.create_string_buffer(entropy)
    source_blob = _DataBlob(len(payload), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_ubyte)))
    entropy_blob = _DataBlob(len(entropy), ctypes.cast(entropy_buffer, ctypes.POINTER(ctypes.c_ubyte)))
    destination = _DataBlob()
    try:
        if protect:
            ok = crypt32.CryptProtectData(
                ctypes.byref(source_blob), "Local instance login", ctypes.byref(entropy_blob),
                None, None, 0x1, ctypes.byref(destination),
            )
        else:
            ok = crypt32.CryptUnprotectData(
                ctypes.byref(source_blob), None, ctypes.byref(entropy_blob),
                None, None, 0x1, ctypes.byref(destination),
            )
        if not ok or not destination.pbData or not 0 < destination.cbData <= maximum_bytes:
            raise CredentialStoreError(_ERROR)
        return ctypes.string_at(destination.pbData, destination.cbData)
    finally:
        ctypes.memset(ctypes.addressof(source_buffer), 0, ctypes.sizeof(source_buffer))
        ctypes.memset(ctypes.addressof(entropy_buffer), 0, ctypes.sizeof(entropy_buffer))
        if destination.pbData:
            ctypes.memset(destination.pbData, 0, destination.cbData)
            kernel32.LocalFree(destination.pbData)


def _validate(username: str, password: str, login_type: str) -> None:
    if (not isinstance(username, str) or not isinstance(password, str)
            or not username.strip() or not password
            or "\x00" in username or "\x00" in password
            or len(username.encode("utf-8")) > _MAX_USERNAME_BYTES
            or len(password.encode("utf-8")) > _MAX_PASSWORD_BYTES):
        raise CredentialStoreError("请输入有效的账号和密码，内容长度须在支持范围内。")
    if not isinstance(login_type, str) or login_type not in _LOGIN_TYPES:
        raise CredentialStoreError("请选择支持的登录类型。")


def _safe_api(function):
    """Never expose credential arguments or underlying exception details."""
    @wraps(function)
    def protected(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except CredentialStoreError:
            raise
        except Exception:
            raise CredentialStoreError(_ERROR) from None
    return protected


@contextmanager
def _mutation(base: Path):
    """Serialize read/modify/write across this user's local Windows processes.

    A named mutex keeps locking state out of files and is released by Windows
    even if the process exits unexpectedly.  An abandoned lock is safe because
    readers only ever observe the old or atomically replaced encrypted file.
    """
    _, entropy = _location(base)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel32.ReleaseMutex.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    mutex = kernel32.CreateMutexW(None, False, "Local\\AndroidGpsLoginVault-" + entropy.hex())
    if not mutex:
        raise CredentialStoreError(_ERROR)
    acquired = False
    try:
        status = kernel32.WaitForSingleObject(mutex, 5000)
        acquired = status in (0, 0x80)  # acquired or abandoned by a terminated process
        if not acquired:
            raise CredentialStoreError("登录资料正在更新，请稍后重试。")
        yield
    finally:
        if acquired:
            kernel32.ReleaseMutex(mutex)
        kernel32.CloseHandle(mutex)


def _validate_id(account_id: str) -> None:
    if (not isinstance(account_id, str) or not account_id or len(account_id) > 80
            or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
                   for c in account_id)):
        raise CredentialStoreError("请选择有效的已保存账号。")


def _validate_label(label: str) -> None:
    if (not isinstance(label, str) or not label.strip() or "\x00" in label
            or len(label.encode("utf-8")) > _MAX_LABEL_BYTES):
        raise CredentialStoreError("请输入有效的账号备注，长度不超过256字节。")


def _empty_vault() -> dict:
    return {"schema_version": 4, "selection_mode": "current",
            "selected_account_id": None, "accounts": []}


def _validate_vault(data: dict) -> None:
    if (not isinstance(data, dict)
            or set(data) != {"schema_version", "selection_mode", "selected_account_id", "accounts"}
            or type(data["schema_version"]) is not int or data["schema_version"] != 4
            or not isinstance(data["selection_mode"], str)
            or data["selection_mode"] not in ("saved", "current")
            or not isinstance(data["accounts"], list)
            or len(data["accounts"]) > _MAX_ACCOUNTS):
        raise CredentialStoreError(_ERROR)
    ids = set()
    for account in data["accounts"]:
        if (not isinstance(account, dict)
                or set(account) != {"id", "label", "username", "password", "login_type"}):
            raise CredentialStoreError(_ERROR)
        _validate_id(account["id"])
        _validate_label(account["label"])
        _validate(account["username"], account["password"], account["login_type"])
        if account["id"] in ids:
            raise CredentialStoreError(_ERROR)
        ids.add(account["id"])
    selected = data["selected_account_id"]
    if selected is not None:
        _validate_id(selected)
        if selected not in ids:
            raise CredentialStoreError(_ERROR)


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise CredentialStoreError(_ERROR)
        result[key] = value
    return result


def _read_vault(base: Path) -> dict:
    """Read legacy records without touching their existing ciphertext."""
    path, entropy = _location(base)
    if not _regular_file(path):
        return _empty_vault()
    with path.open("rb") as handle:
        encrypted = handle.read(_MAX_FILE_BYTES + 1)
    if (not encrypted.startswith(_MAGIC)
            or not len(_MAGIC) < len(encrypted) <= _MAX_FILE_BYTES):
        raise CredentialStoreError(_ERROR)
    payload = _dpapi(encrypted[len(_MAGIC):], entropy, protect=False)
    if len(payload) > _MAX_PLAINTEXT_BYTES:
        raise CredentialStoreError(_ERROR)
    data = json.loads(payload.decode("utf-8"), object_pairs_hook=_json_object)
    if not isinstance(data, dict) or type(data.get("schema_version")) is not int:
        raise CredentialStoreError(_ERROR)
    version = data["schema_version"]
    if version in (1, 2):
        expected = {"schema_version", "username", "password"}
        if version == 2:
            expected.add("login_type")
        if set(data) != expected:
            raise CredentialStoreError(_ERROR)
        login_type = data.get("login_type", "sports")
        _validate(data["username"], data["password"], login_type)
        data = {"schema_version": 4, "selection_mode": "saved",
                "selected_account_id": _LEGACY_ACCOUNT_ID,
                "accounts": [{"id": _LEGACY_ACCOUNT_ID, "label": "默认账号",
                              "username": data["username"], "password": data["password"],
                              "login_type": login_type}]}
    elif version == 3:
        if set(data) != {"schema_version", "selected_account_id", "accounts"}:
            raise CredentialStoreError(_ERROR)
        mode = "current" if data["accounts"] == [] and data["selected_account_id"] is None else "saved"
        data = dict(data, schema_version=4, selection_mode=mode)
    _validate_vault(data)
    return data


def _write_vault(base: Path, data: dict) -> None:
    """Write ciphertext only, preserving the prior file on every failure."""
    temporary: str | None = None
    try:
        _validate_vault(data)
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(payload) > _MAX_PLAINTEXT_BYTES:
            raise CredentialStoreError(_ERROR)
        path, entropy = _location(base, create=True)
        _regular_file(path, check_size=False)
        encrypted = _MAGIC + _dpapi(payload, entropy, protect=True)
        if len(encrypted) > _MAX_FILE_BYTES:
            raise CredentialStoreError(_ERROR)
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent,
                                         prefix=".login-", suffix=".tmp", delete=False) as handle:
            temporary = handle.name
            handle.write(encrypted)
            handle.flush()
            os.fsync(handle.fileno())
        _regular_file(path, check_size=False)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass  # Any leftover file contains ciphertext only.


def _account(vault: dict, account_id: str) -> dict:
    _validate_id(account_id)
    for account in vault["accounts"]:
        if account["id"] == account_id:
            return account
    raise CredentialStoreError("该账号已不存在，请重新选择。")


def _shared(base: Path):
    # Lazy loading preserves legacy instance storage without initialization.
    # A damaged marker/library raises; it must never select a legacy fallback.
    import shared_accounts
    return shared_accounts if shared_accounts.library_enabled(base) else None


@_safe_api
def shared_library_enabled(base: Path) -> bool:
    """Report explicit activation; malformed shared state is an error."""
    return _shared(base) is not None


@_safe_api
def assert_credentials_current(base: Path, credentials: dict) -> None:
    """Recheck a shared login snapshot without exposing any credential values."""
    shared = _shared(base)
    if shared is not None:
        shared.assert_credentials_current(base, credentials)


@_safe_api
def list_accounts(base: Path) -> list[dict]:
    """Expose account IDs, user-supplied labels and selection, never credentials."""
    shared = _shared(base)
    if shared is not None:
        return shared.list_accounts(base)
    vault = _read_vault(base)
    return [{"id": account["id"], "label": account["label"],
             "selected": (vault["selection_mode"] == "saved"
                          and account["id"] == vault["selected_account_id"])}
            for account in vault["accounts"]]


@_safe_api
def get_account_info(base: Path, account_id: str) -> dict:
    """Read one explicitly requested profile's label and sports number only.

    The password is never returned, and inspecting a profile does not select it
    or change the current-session mode. General profile listings stay minimal.
    """
    _validate_id(account_id)
    shared = _shared(base)
    if shared is not None:
        return shared.get_account_info(base, account_id)
    account = _account(_read_vault(base), account_id)
    return {"id": account["id"], "label": account["label"],
            "username": account["username"]}


@_safe_api
def selected_account_id(base: Path) -> str | None:
    shared = _shared(base)
    if shared is not None:
        return shared.selected_account_id(base)
    vault = _read_vault(base)
    return vault["selected_account_id"] if vault["selection_mode"] == "saved" else None


@_safe_api
def use_current_account(base: Path, *, edit_lock_token=None) -> None:
    """Use the account already signed in; never select saved login credentials.

    The explicit choice lives in the same atomic encrypted vault as profiles.
    Saved profiles and their prior selection remain available for later manual
    selection, including when no credentials have ever been stored here.
    """
    shared = _shared(base)
    if shared is not None:
        return shared.use_current_account(base, edit_lock_token=edit_lock_token)
    with _mutation(base):
        vault = _read_vault(base)
        vault["selection_mode"] = "current"
        _write_vault(base, vault)


@_safe_api
def is_current_account(base: Path) -> bool:
    """Use the existing session by default; damaged records are never ignored."""
    shared = _shared(base)
    if shared is not None:
        return shared.is_current_account(base)
    return _read_vault(base)["selection_mode"] == "current"


@_safe_api
def save_account(base: Path, label: str, username: str, password: str, *,
                 account_id: str | None = None, edit_lock_token=None) -> str:
    """Add a sports-account profile, or update exactly the supplied existing ID.

    Saving profiles never changes the login target or selection mode.  Only
    select_account explicitly chooses a saved login.  Existing, damaged or
    undecryptable records are never discarded.
    """
    shared = _shared(base)
    if shared is not None:
        return shared.save_account(base, label, username, password,
                                   account_id=account_id, edit_lock_token=edit_lock_token)
    _validate_label(label)
    _validate(username, password, "sports")
    if account_id is not None:
        _validate_id(account_id)
    with _mutation(base):
        vault = _read_vault(base)
        if account_id is None:
            if len(vault["accounts"]) >= _MAX_ACCOUNTS:
                raise CredentialStoreError("此模拟器已保存64个账号，请先删除不用的账号。")
            account_id = "acct_" + uuid.uuid4().hex
            vault["accounts"].append({"id": account_id, "label": label,
                                      "username": username, "password": password,
                                      "login_type": "sports"})
        else:
            account = _account(vault, account_id)
            account.update(label=label, username=username, password=password, login_type="sports")
        _write_vault(base, vault)
        return account_id


@_safe_api
def select_account(base: Path, account_id: str, *, edit_lock_token=None) -> None:
    shared = _shared(base)
    if shared is not None:
        return shared.select_account(base, account_id, edit_lock_token=edit_lock_token)
    with _mutation(base):
        vault = _read_vault(base)
        _account(vault, account_id)
        vault["selected_account_id"] = account_id
        vault["selection_mode"] = "saved"
        _write_vault(base, vault)


@_safe_api
def delete_account(base: Path, account_id: str, *, edit_lock_token=None) -> None:
    """Delete one exact profile; deleting selection never picks another account."""
    shared = _shared(base)
    if shared is not None:
        return shared.delete_account(base, account_id, edit_lock_token=edit_lock_token)
    with _mutation(base):
        vault = _read_vault(base)
        _account(vault, account_id)
        vault["accounts"] = [a for a in vault["accounts"] if a["id"] != account_id]
        if vault["selected_account_id"] == account_id:
            vault["selected_account_id"] = None
        _write_vault(base, vault)


@_safe_api
def save_credentials(base: Path, username: str, password: str, *, login_type: str = "sports") -> None:
    """Compatibility API: explicitly set credentials as the saved login target.

    New profile-management callers must use save_account to save without
    changing the active target, then select_account only on user selection.
    """
    shared = _shared(base)
    if shared is not None:
        return shared.save_credentials(base, username, password, login_type=login_type)
    _validate(username, password, login_type)
    with _mutation(base):
        vault = _read_vault(base)
        selected = vault["selected_account_id"]
        if selected is None:
            if len(vault["accounts"]) >= _MAX_ACCOUNTS:
                raise CredentialStoreError("此模拟器已保存64个账号，请先删除不用的账号。")
            selected = "acct_" + uuid.uuid4().hex
            vault["accounts"].append({"id": selected, "label": "默认账号",
                                      "username": username, "password": password,
                                      "login_type": login_type})
            vault["selected_account_id"] = selected
        else:
            _account(vault, selected).update(username=username, password=password,
                                             login_type=login_type)
        vault["selection_mode"] = "saved"
        _write_vault(base, vault)


@_safe_api
def load_credentials(base: Path) -> dict | None:
    """Return only the selected profile, or None if absent or unselected.

    Explicit current-session mode returns None even with saved profiles present.
    Legacy files map to saved selection without rewriting their ciphertext.
    account_id identifies the chosen profile in the same instance.
    """
    shared = _shared(base)
    if shared is not None:
        return shared.load_credentials(base)
    vault = _read_vault(base)
    if vault["selection_mode"] == "current":
        return None
    selected = vault["selected_account_id"]
    if selected is None:
        return None
    account = _account(vault, selected)
    return {"username": account["username"], "password": account["password"],
            "login_type": account["login_type"], "account_id": selected}


@_safe_api
def delete_credentials(base: Path) -> None:
    """Explicitly forget all profiles, including damaged ciphertext if present."""
    shared = _shared(base)
    if shared is not None:
        return shared.delete_credentials(base)
    with _mutation(base):
        path, _ = _location(base)
        if _regular_file(path, check_size=False):
            path.unlink()


@_safe_api
def credentials_present(base: Path) -> bool:
    """Check file presence without decrypting; this does not imply selection."""
    shared = _shared(base)
    if shared is not None:
        return shared.credentials_present(base)
    path, _ = _location(base)
    return _regular_file(path, check_size=False)
