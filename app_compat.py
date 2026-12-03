"""Read-only app-version compatibility. Never infer login from a version check.

No UI, account data or package dumps are persisted. Only the explicitly verified
version may perform automated UI changes; matching selectors on a newer version
are observations, not authorization to operate it.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
import time
from typing import Callable

PACKAGE = "com.gkid.crazyrope"
SUPPORTED_VERSION_NAME = "4.1.30"
SUPPORTED_VERSION_CODE = "8426"


class CompatibilityError(RuntimeError):
    def __init__(self, version: "AppVersion"):
        self.version = version
        self.code = "app_version_" + version.state
        super().__init__(version.message + " " + version.action)


@dataclass(frozen=True)
class AppVersion:
    state: str
    name: str | None = None
    code: str | None = None

    @property
    def automatic_actions_allowed(self) -> bool:
        return self.state == "verified"

    @property
    def message(self) -> str:
        if self.state == "verified":
            return f"应用版本 {self.name}（{self.code}）已核验。"
        if self.state == "unverified":
            return f"当前应用版本 {self.name}（{self.code}）尚未核验兼容性。"
        if self.state == "not_installed":
            return "此模拟器尚未安装天天跳绳。"
        return "暂未完整读到应用版本，尚不能确认兼容性。"

    @property
    def action(self) -> str:
        if self.state == "verified":
            return ""
        if self.state == "unverified":
            return "可先进行只读状态检查；需完成新版界面核验后才能自动操作，重新登录不能解决版本兼容问题。"
        if self.state == "not_installed":
            return "请先在此模拟器安装应用，再重新检查。"
        return "请等待模拟器和应用就绪后重新检查；此次不会填写、切换或提交账号。"

    def as_dict(self) -> dict:
        return {"state": self.state, "name": self.name, "code": self.code,
                "automatic_actions_allowed": self.automatic_actions_allowed,
                "message": self.message, "action": self.action}


def parse_package_version(text: str | bytes) -> AppVersion:
    """Require a complete, unambiguous pair, including the numeric build code."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    if not isinstance(text, str) or not text or len(text) > 8 * 1024 * 1024:
        return AppVersion("unreadable")
    # Explicit scoped-package absence only. Empty/truncated output is not proof
    # that an app was uninstalled, and never proof that an account logged out.
    absent = re.search(r"(?:Unable to find package|Unknown package)\s*[:\s]*"
                       + re.escape(PACKAGE) + r"(?:\s|$)|Package\s+"
                       + re.escape(PACKAGE) + r"\s+was not found(?:\s|$)", text, re.I)
    names = re.findall(r"\bversionName=([^\s\x00-\x1f]+)(?=\s|$)", text)
    codes = re.findall(r"\bversionCode=([0-9]+)(?=\s|$)", text)
    if absent and not names and not codes:
        return AppVersion("not_installed")
    if (len(re.findall(r"\bversionName=", text)) != len(names)
            or len(re.findall(r"\bversionCode=", text)) != len(codes)
            or len(set(names)) != 1 or len(set(codes)) != 1
            or not re.fullmatch(r"[0-9][A-Za-z0-9._+~\-]{0,63}", names[0])
            or len(codes[0]) > 20):
        return AppVersion("unreadable")
    name, code = names[0], str(int(codes[0]))
    state = ("verified" if (name, code) == (SUPPORTED_VERSION_NAME, SUPPORTED_VERSION_CODE)
             else "unverified")
    return AppVersion(state, name, code)


def inspect_package_version(call: Callable[..., bytes]) -> AppVersion:
    # Android can acknowledge dumpsys before Package Manager finishes returning
    # the package record immediately after boot. Retry incomplete observations
    # only; a genuine new version or explicit absence is already conclusive.
    for attempt in range(3):
        version = parse_package_version(call("shell", "dumpsys", "package", PACKAGE))
        if version.state != "unreadable" or attempt == 2:
            return version
        time.sleep(0.3 * (attempt + 1))
    return AppVersion("unreadable")


def require_verified(version: AppVersion) -> None:
    if not isinstance(version, AppVersion) or not version.automatic_actions_allowed:
        raise CompatibilityError(version if isinstance(version, AppVersion) else AppVersion("unreadable"))


def account_fingerprint(serial: str, avd: str, sports_number: str) -> str | None:
    """An opaque, instance-bound anchor from an ordinary visible account field.

    It is for comparing the same observed account before/after a task. It is
    neither an authentication token nor a replacement for checking the UI.
    """
    if (not re.fullmatch(r"emulator-[0-9]+", serial or "") or not avd
            or not re.fullmatch(r"[0-9]{1,32}", sports_number or "")):
        return None
    data = "\0".join(("codex.crazyrope.visible-account.v1", serial, avd, sports_number))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()
