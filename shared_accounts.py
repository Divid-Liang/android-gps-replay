"""One encrypted profile library, with a separately encrypted target per instance.

Activation is an explicit, transactional local migration. Merely importing this
module, checking its marker, or reading profiles never initializes storage and
never contacts a device. Original instance vaults remain untouched backups.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from types import SimpleNamespace
import uuid

import credential_store as legacy


MARKER = "shared-accounts-enabled.json"
LIBRARY = "shared-accounts.bin"
SELECTION = "shared-account-selection.bin"
MAX_ACCOUNTS = 2048
MAX_BYTES = 32 * 1024 * 1024
_MAGIC = b"SHARED-ACCOUNTS-DPAPI\x00\x01"
_ERROR = "共享账号资料暂不能安全读取，请保留现有文件并检查账号库；未改选其他账号。"
_BUSY = "相关模拟器正在登录、运行或状态待确认，请先结束该操作再修改账号资料。"
_SELECTED = "该账号仍被某台模拟器选用，请先将相关模拟器改为当前账号或其他账号，再删除。"
_CHANGED = "目标账号或保存资料已变化，请重新选择后再登录；本次未继续提交。"
_ID = re.compile(r"[0-9]{2}\Z")


def _fail(message=_ERROR):
    raise legacy.CredentialStoreError(message)


def _safe(function):
    return legacy._safe_api(function)


def _linklike(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _directory(path: Path) -> Path:
    """Reject redirected ancestors before resolving an existing directory."""
    legacy._windows()
    path = Path(path)
    if ".." in path.parts:
        _fail()
    absolute = Path(os.path.abspath(path))
    if any(_linklike(part) for part in (absolute, *absolute.parents)):
        _fail()
    if not absolute.is_dir():
        _fail()
    # Windows may supply a legitimate 8.3 spelling for TEMP. Redirected
    # ancestors were rejected above; canonicalize only that harmless alias.
    return absolute.resolve(strict=True)


def _private(base: Path, *, create=False) -> Path:
    base = _directory(base)
    private = base / ".private"
    if _linklike(private) or (private.exists() and not private.is_dir()):
        _fail()
    if create:
        private.mkdir(mode=0o700, exist_ok=True)
    return private


def _regular(path: Path, *, limit=MAX_BYTES, allow_empty=False) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISREG(info.st_mode) or _linklike(path) or info.st_nlink != 1
            or not (0 if allow_empty else 1) <= info.st_size <= limit):
        _fail()
    return True


def _read_raw(path: Path, *, limit=MAX_BYTES) -> bytes:
    if not _regular(path, limit=limit):
        _fail()
    before = path.lstat()
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        actual = os.fstat(stream.fileno())
        if ((actual.st_dev, actual.st_ino) != (before.st_dev, before.st_ino)
                or actual.st_nlink != 1 or not stat.S_ISREG(actual.st_mode)
                or getattr(actual, "st_file_attributes", 0) & 0x400):
            _fail()
        raw = stream.read(limit + 1)
    if not 0 < len(raw) <= limit:
        _fail()
    return raw


def _root_key(root: Path) -> str:
    return hashlib.sha256(os.path.normcase(str(root)).encode("utf-8")).hexdigest()


def _entropy(root: Path, role: str, base: Path | None = None) -> bytes:
    values = ["android-gps-replay/shared-account-library/v1", _root_key(root), role]
    if base is not None:
        values.append(os.path.normcase(str(base)))
    return hashlib.sha256("\x00".join(values).encode("utf-8")).digest()


def _decode_json(raw: bytes) -> dict:
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=legacy._json_object)
    if not isinstance(value, dict):
        _fail()
    return value


def _json(data: dict) -> bytes:
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_BYTES - 65536:
        _fail()
    return raw


def _encrypted(data: dict, entropy: bytes) -> bytes:
    raw = _MAGIC + legacy._dpapi(_json(data), entropy, protect=True, maximum_bytes=MAX_BYTES)
    if len(raw) > MAX_BYTES:
        _fail()
    # Validate encryption before any destination is replaced or published.
    if _decode_cipher(raw, entropy) != data:
        _fail()
    return raw


def _decode_cipher(raw: bytes, entropy: bytes) -> dict:
    if not raw.startswith(_MAGIC) or not len(_MAGIC) < len(raw) <= MAX_BYTES:
        _fail()
    plaintext = legacy._dpapi(raw[len(_MAGIC):], entropy, protect=False, maximum_bytes=MAX_BYTES)
    if len(plaintext) > MAX_BYTES - 65536:
        _fail()
    return _decode_json(plaintext)


def _write_raw(path: Path, raw: bytes, *, must_be_new=False) -> None:
    """Atomic file replacement; a failed stage contains ciphertext only."""
    _private(path.parent.parent, create=True)
    existed = _regular(path, allow_empty=True)
    if must_be_new and existed:
        _fail()
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, prefix=".shared-",
                                         suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        # Recheck at publication, including reparse and hard-link rejection.
        if must_be_new and path.exists():
            _fail()
        _regular(path, allow_empty=True)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass


@contextmanager
def _mutex(root: Path):
    """Cross-process and cross-instance serialization, released on process exit."""
    root = _directory(root)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateMutexW(None, False, "Local\\AndroidGpsSharedAccounts-" + _root_key(root))
    if not handle:
        _fail()
    acquired = False
    try:
        acquired = kernel.WaitForSingleObject(handle, 5000) in (0, 128)
        if not acquired:
            _fail("共享账号资料正在更新，请稍后重试。")
        yield
    finally:
        if acquired:
            kernel.ReleaseMutex(handle)
        kernel.CloseHandle(handle)


def _row(root: Path, identifier: str, serial: str, avd: str, directory: Path) -> dict:
    if not isinstance(identifier, str) or _ID.fullmatch(identifier) is None or not 1 <= int(identifier) <= 20:
        _fail()
    expected = root if identifier == "01" else root / "instances" / identifier
    expected_serial = f"emulator-{5560 + (int(identifier) - 1) * 2}"
    expected_avd = "Codex_GPS_Test_API35" if identifier == "01" else f"Codex_GPS_Account{identifier}_API35"
    if (_directory(directory) != expected or serial != expected_serial or avd != expected_avd):
        _fail()
    return {"identifier": identifier, "serial": serial, "avd_name": avd}


def _base(root: Path, row: dict) -> Path:
    return root if row["identifier"] == "01" else root / "instances" / row["identifier"]


def _validate_registry(root: Path, registry: dict) -> dict:
    if (set(registry) != {"schema_version", "root_fingerprint", "instances"}
            or type(registry["schema_version"]) is not int or registry["schema_version"] != 1
            or registry["root_fingerprint"] != _root_key(root)
            or not isinstance(registry["instances"], list) or not 1 <= len(registry["instances"]) <= 20):
        _fail()
    ids = set()
    for row in registry["instances"]:
        if not isinstance(row, dict) or set(row) != {"identifier", "serial", "avd_name"}:
            _fail()
        checked = _row(root, row["identifier"], row["serial"], row["avd_name"], _base(root, row))
        if checked != row or row["identifier"] in ids:
            _fail()
        ids.add(row["identifier"])
    if "01" not in ids:
        _fail()
    return registry


def _registry(root: Path) -> dict:
    return _validate_registry(root, _decode_json(_read_raw(_private(root) / MARKER, limit=32768)))


def _context(base: Path) -> tuple[Path, dict, dict] | None:
    """Only root itself or a registered root/instances/NN may join a library."""
    base = _directory(base)
    own_private = _private(base)
    root = base.parent.parent if base.parent.name == "instances" and _ID.fullmatch(base.name) else base
    root = _directory(root)
    marker = _private(root) / MARKER
    if not marker.exists() and not _linklike(marker):
        if ((_private(root) / LIBRARY).exists() or (_private(base) / SELECTION).exists()
                or _linklike(_private(root) / LIBRARY) or _linklike(own_private / SELECTION)):
            _fail()
        # A nested/copied directory cannot quietly become a local legacy vault.
        for parent in base.parents:
            if (_private(parent) / MARKER).exists() or _linklike(parent / ".private" / MARKER):
                _fail()
        return None
    registry = _registry(root)
    matches = [row for row in registry["instances"] if _base(root, row) == base]
    if len(matches) != 1:
        _fail()
    return root, registry, matches[0]


@_safe
def library_enabled(base: Path) -> bool:
    if ".." in Path(base).parts:
        # Keep the legacy API's normalized-path compatibility only where no
        # shared library exists. Shared membership itself requires a fixed path.
        if _context(Path(base).resolve(strict=True)) is not None:
            _fail()
        return False
    return _context(base) is not None


def _validate_library(data: dict) -> dict:
    if (set(data) != {"schema_version", "accounts"} or type(data["schema_version"]) is not int
            or data["schema_version"] != 1 or not isinstance(data["accounts"], list)
            or len(data["accounts"]) > MAX_ACCOUNTS):
        _fail()
    ids = set()
    for account in data["accounts"]:
        if not isinstance(account, dict) or set(account) != {"id", "label", "username", "password", "login_type", "revision"}:
            _fail()
        legacy._validate_id(account["id"])
        legacy._validate_label(account["label"])
        legacy._validate(account["username"], account["password"], account["login_type"])
        if (account["id"] in ids or not isinstance(account["revision"], str)
                or re.fullmatch(r"[0-9a-f]{32}", account["revision"]) is None):
            _fail()
        ids.add(account["id"])
    return data


def _read_library(root: Path) -> dict:
    return _validate_library(_decode_cipher(_read_raw(_private(root) / LIBRARY), _entropy(root, "library")))


def _read_selection(root: Path, row: dict, library: dict) -> dict:
    base = _base(root, row)
    value = _decode_cipher(_read_raw(_private(base) / SELECTION), _entropy(root, "selection", base))
    if (set(value) != {"schema_version", "selection_mode", "selected_account_id"}
            or type(value["schema_version"]) is not int or value["schema_version"] != 1
            or value["selection_mode"] not in ("current", "saved")):
        _fail()
    if value["selected_account_id"] is not None:
        legacy._validate_id(value["selected_account_id"])
        if (value["selection_mode"] == "saved"
                and value["selected_account_id"] not in {a["id"] for a in library["accounts"]}):
            _fail()
    return value


def _write_library(root: Path, data: dict) -> None:
    _validate_library(data)
    _write_raw(_private(root) / LIBRARY, _encrypted(data, _entropy(root, "library")))


def _write_selection(root: Path, row: dict, data: dict) -> None:
    base = _base(root, row)
    _write_raw(_private(base) / SELECTION, _encrypted(data, _entropy(root, "selection", base)))


@contextmanager
def _state(base: Path):
    context = _context(base)
    if context is None:
        _fail()
    root, _, _ = context
    with _mutex(root):
        # Resolve everything again while holding the one library lock.
        context = _context(base)
        if context is None or context[0] != root:
            _fail()
        _, registry, row = context
        library = _read_library(root)
        selection = _read_selection(root, row, library)
        yield root, registry, row, library, selection


def _idle(root: Path, row: dict, *, edit_lock_token=None, caller_base=None) -> None:
    base = _base(root, row)
    for name in ("oneclick-run.lock", "campus-replay.lock"):
        lock = base / name
        if lock.exists() or _linklike(lock):
            _fail(_BUSY)
    lock = base / "login.lock"
    if lock.exists() or _linklike(lock):
        allowed = False
        if (caller_base == base and isinstance(edit_lock_token, str)
                and re.fullmatch(r"[0-9a-f]{32}", edit_lock_token)):
            try:
                value = _decode_json(_read_raw(lock, limit=4096))
                allowed = (type(value.get("pid")) is int and value["pid"] == os.getpid()
                           and value.get("token") == edit_lock_token)
            except Exception:
                allowed = False
        if not allowed:
            _fail(_BUSY)
    # Strict passive task inspection includes live and uncertain ownership.
    import manager_tasks
    instance = SimpleNamespace(directory=base, identifier=row["identifier"], serial=row["serial"], avd_name=row["avd_name"])
    if manager_tasks.inspect(instance).get("blocked", True):
        _fail(_BUSY)


def _references(root: Path, registry: dict, library: dict, account_id: str) -> list[dict]:
    result = []
    for row in registry["instances"]:
        selection = _read_selection(root, row, library)
        if selection["selection_mode"] == "saved" and selection["selected_account_id"] == account_id:
            result.append(row)
    return result


def _edit_guards(root, registry, row, library, account_id, edit_lock_token):
    caller = _base(root, row)
    _idle(root, row, edit_lock_token=edit_lock_token, caller_base=caller)
    if account_id is not None:
        for reference in _references(root, registry, library, account_id):
            if reference != row:
                _idle(root, reference)


def _source_label(label: str, identifier: str) -> str:
    suffix = " [来自" + identifier + "]"
    while len((label + suffix).encode("utf-8")) > legacy._MAX_LABEL_BYTES:
        label = label[:-1]
    return label + suffix


def _migration(root: Path, rows: list[dict], library: dict):
    selections = []
    snapshots = []
    for row in rows:
        base = _base(root, row)
        before = _legacy_signature(base)
        vault = legacy._read_vault(base)
        if before != _legacy_signature(base):
            _fail()
        snapshots.append((row, before))
        mapping = {}
        for account in vault["accounts"]:
            account_id = "shared_" + hashlib.sha256((row["identifier"] + "\x00" + account["id"]).encode("utf-8")).hexdigest()[:40]
            mapping[account["id"]] = account_id
            if any(old["id"] == account_id for old in library["accounts"]):
                _fail()
            library["accounts"].append(dict(account, id=account_id, label=_source_label(account["label"], row["identifier"]), revision=uuid.uuid4().hex))
        selected = mapping.get(vault["selected_account_id"])
        selection = {"schema_version": 1, "selection_mode": vault["selection_mode"], "selected_account_id": selected}
        selections.append((row, selection))
    _validate_library(library)
    return selections, snapshots


def _legacy_signature(base: Path):
    path, _ = legacy._location(base)
    if not legacy._regular_file(path):
        return None
    return hashlib.sha256(_read_raw(path, limit=legacy._MAX_FILE_BYTES)).digest()


def _publish_migration(root, requested, new_rows, library, existing, marker):
    # The original per-instance mutation mutexes also exclude old-version
    # writers during migration, not just new shared-library processes.
    with ExitStack() as sources:
        for row in new_rows:
            sources.enter_context(legacy._mutation(_base(root, row)))
            _idle(root, row)
            target = _private(_base(root, row)) / SELECTION
            if target.exists() or _linklike(target):
                _fail()
        # Finish validation/encryption before publishing any new destination.
        selections, snapshots = _migration(root, new_rows, library)
        publications = [(_private(_base(root, row), create=True) / SELECTION,
                         _encrypted(selection, _entropy(root, "selection", _base(root, row))))
                        for row, selection in selections]
        library_path = _private(root, create=True) / LIBRARY
        encrypted_library = _encrypted(library, _entropy(root, "library"))
        old_library = _read_raw(library_path) if existing else None
        marker_raw = _json(requested)
        # Do not silently omit a concurrent write from an uncoordinated tool,
        # or publish while a previously idle instance has acquired a task lock.
        for row, before in snapshots:
            _idle(root, row)
            if before != _legacy_signature(_base(root, row)):
                _fail("原账号资料在迁移期间发生变化，请稍后重新打开管理器；现有资料已保留。")
        created = []
        library_written = False
        try:
            for path, raw in publications:
                _write_raw(path, raw, must_be_new=True)
                created.append(path)
            _write_raw(library_path, encrypted_library, must_be_new=not existing)
            library_written = True
            if not existing:
                created.append(library_path)
            # Last-minute checks still roll back only this call's files.
            for row, before in snapshots:
                _idle(root, row)
                if before != _legacy_signature(_base(root, row)):
                    _fail("原账号资料在迁移期间发生变化，请稍后重新打开管理器；现有资料已保留。")
            _write_raw(marker, marker_raw, must_be_new=not existing)
        except Exception:
            if existing and library_written and old_library is not None:
                _write_raw(library_path, old_library)
            for path in reversed(created):
                try:
                    path.unlink()
                except OSError:
                    pass
            raise


@_safe
def initialize(root: Path, instances) -> dict:
    """Explicit migration/extension. Publish the nonsensitive registry last.

    No existing legacy vault is rewritten. On failure, only newly published
    files from this call are removed; a partial/crashed migration stays blocked
    rather than falling back to a stale legacy target.
    """
    root = _directory(root)
    rows = []
    for instance in instances:
        if isinstance(instance, dict):
            identifier = instance.get("identifier", instance.get("id"))
            serial, avd = instance.get("serial"), instance.get("avd_name")
            directory = Path(instance.get("directory", root if identifier == "01" else root / "instances" / str(identifier)))
            if not directory.is_absolute():
                directory = root / directory
        else:
            identifier, serial, avd, directory = instance.identifier, instance.serial, instance.avd_name, Path(instance.directory)
        rows.append(_row(root, identifier, serial, avd, directory))
    rows.sort(key=lambda item: item["identifier"])
    requested = _validate_registry(root, {"schema_version": 1, "root_fingerprint": _root_key(root), "instances": rows})
    with _mutex(root):
        marker = _private(root) / MARKER
        existing = marker.exists() or _linklike(marker)
        if existing:
            registry = _registry(root)
            if any(row not in rows for row in registry["instances"]):
                _fail()
            library = _read_library(root)
            for row in registry["instances"]:
                _read_selection(root, row, library)
            new_rows = [row for row in rows if row not in registry["instances"]]
            if not new_rows:
                return {"enabled": True, "instance_count": len(rows), "account_count": len(library["accounts"]), "already_initialized": True}
        else:
            if (_private(root) / LIBRARY).exists() or _linklike(_private(root) / LIBRARY):
                _fail()
            library = {"schema_version": 1, "accounts": []}
            new_rows = rows
        _publish_migration(root, requested, new_rows, library, existing, marker)
        return {"enabled": True, "instance_count": len(rows), "account_count": len(library["accounts"]), "already_initialized": False}


@_safe
def list_accounts(base: Path) -> list[dict]:
    with _state(base) as (_, _, _, library, selection):
        return [{"id": account["id"], "label": account["label"], "selected": selection["selection_mode"] == "saved" and selection["selected_account_id"] == account["id"]}
                for account in library["accounts"]]


@_safe
def get_account_info(base: Path, account_id: str) -> dict:
    """Read the requested sports number without exposing a password or selecting."""
    legacy._validate_id(account_id)
    with _state(base) as (_, _, _, library, _):
        account = legacy._account(library, account_id)
        return {"id": account["id"], "label": account["label"],
                "username": account["username"]}


@_safe
def selected_account_id(base: Path) -> str | None:
    with _state(base) as (_, _, _, _, selection):
        return selection["selected_account_id"] if selection["selection_mode"] == "saved" else None


@_safe
def is_current_account(base: Path) -> bool:
    with _state(base) as (_, _, _, _, selection):
        return selection["selection_mode"] == "current"


@_safe
def use_current_account(base: Path, *, edit_lock_token=None) -> None:
    with _state(base) as (root, _, row, _, selection):
        _idle(root, row, edit_lock_token=edit_lock_token, caller_base=_base(root, row))
        selection["selection_mode"] = "current"
        _write_selection(root, row, selection)


@_safe
def select_account(base: Path, account_id: str, *, edit_lock_token=None) -> None:
    with _state(base) as (root, _, row, library, selection):
        legacy._account(library, account_id)
        _idle(root, row, edit_lock_token=edit_lock_token, caller_base=_base(root, row))
        selection.update(selection_mode="saved", selected_account_id=account_id)
        _write_selection(root, row, selection)


@_safe
def save_account(base: Path, label: str, username: str, password: str, *, account_id=None, edit_lock_token=None) -> str:
    legacy._validate_label(label)
    legacy._validate(username, password, "sports")
    if account_id is not None:
        legacy._validate_id(account_id)
    with _state(base) as (root, registry, row, library, _):
        _edit_guards(root, registry, row, library, account_id, edit_lock_token)
        if account_id is None:
            if len(library["accounts"]) >= MAX_ACCOUNTS:
                _fail("共享账号库已达到2048个资料，请先删除不用的资料。")
            account_id = "acct_" + uuid.uuid4().hex
            library["accounts"].append(dict(id=account_id, label=label, username=username, password=password, login_type="sports", revision=uuid.uuid4().hex))
        else:
            legacy._account(library, account_id).update(label=label, username=username, password=password, login_type="sports", revision=uuid.uuid4().hex)
        _write_library(root, library)
        return account_id


@_safe
def delete_account(base: Path, account_id: str, *, edit_lock_token=None) -> None:
    with _state(base) as (root, registry, row, library, _):
        legacy._account(library, account_id)
        _edit_guards(root, registry, row, library, account_id, edit_lock_token)
        if _references(root, registry, library, account_id):
            _fail(_SELECTED)
        library["accounts"] = [account for account in library["accounts"] if account["id"] != account_id]
        _write_library(root, library)


@_safe
def load_credentials(base: Path) -> dict | None:
    with _state(base) as (_, _, _, library, selection):
        selected = selection["selected_account_id"]
        if selection["selection_mode"] == "current" or selected is None:
            return None
        account = legacy._account(library, selected)
        return {"account_id": selected, "username": account["username"], "password": account["password"], "login_type": account["login_type"], "profile_revision": account["revision"]}


@_safe
def assert_credentials_current(base: Path, credentials: dict) -> None:
    actual = load_credentials(base)
    fields = ("account_id", "username", "password", "login_type", "profile_revision")
    if (not isinstance(credentials, dict) or actual is None
            or any(credentials.get(field) != actual.get(field) for field in fields)):
        _fail(_CHANGED)


@_safe
def credentials_present(base: Path) -> bool:
    with _state(base) as (_, _, _, library, _):
        return bool(library["accounts"])


@_safe
def delete_credentials(base: Path) -> None:
    """Compatibility clear is local: never erase a shared profile library."""
    use_current_account(base)


@_safe
def save_credentials(base: Path, username: str, password: str, *, login_type="sports") -> None:
    legacy._validate(username, password, login_type)
    with _state(base) as (root, registry, row, library, selection):
        selected = selection["selected_account_id"]
        if selected not in {account["id"] for account in library["accounts"]}:
            selected = None
        _edit_guards(root, registry, row, library, selected, None)
        if selected is None:
            if len(library["accounts"]) >= MAX_ACCOUNTS:
                _fail("共享账号库已达到2048个资料，请先删除不用的资料。")
            selected = "acct_" + uuid.uuid4().hex
            library["accounts"].append(dict(id=selected, label="默认账号", username=username, password=password, login_type=login_type, revision=uuid.uuid4().hex))
        else:
            legacy._account(library, selected).update(username=username, password=password, login_type=login_type, revision=uuid.uuid4().hex)
        selection.update(selection_mode="saved", selected_account_id=selected)
        library_path = _private(root) / LIBRARY
        prior = _read_raw(library_path)
        encrypted_selection = _encrypted(selection, _entropy(root, "selection", _base(root, row)))
        _write_library(root, library)
        try:
            _write_raw(_private(_base(root, row)) / SELECTION, encrypted_selection)
        except Exception:
            _write_raw(library_path, prior)
            raise
