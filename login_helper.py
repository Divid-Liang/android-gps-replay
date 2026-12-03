"""Conservative, ordinary UI login for one explicitly configured emulator.

Credentials remain in Windows DPAPI storage and are sent to adb through stdin.
UI dumps stay in memory. Unknown screens, consent and verification stop the flow.
This module never starts an exercise. Account switching uses the ordinary
logout confirmation only when explicitly requested; app data is never cleared.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import time
from typing import Callable
import xml.etree.ElementTree as ET

import app_compat
import ui_sampling
import unicode_input
import campus_popups

PACKAGE = "com.gkid.crazyrope"
HOME_ACTIVITY = PACKAGE + ".ui.home.HomeActivity"
VERSION_CODE = app_compat.SUPPORTED_VERSION_CODE
VERSION_NAME = app_compat.SUPPORTED_VERSION_NAME
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

ENTRY_ACTIVITY = PACKAGE + ".ui.login.OneKeyLoginActivity"
ENTRY_ACTIVITIES = frozenset({ENTRY_ACTIVITY, PACKAGE + ".ui.login.LogInEntranceActivity"})
START_ACTIVITY = PACKAGE + ".ui.splash.StartPageActivity"
SETTINGS_ACTIVITY = PACKAGE + ".ui.settings.SettingActivity"
TARGET_ACTIVITY = PACKAGE + ".ui.run.RunOutsideTargetActivity"

_RUNNING_ACTIVITY_NAMES = frozenset({"RunOutsideActivity", "CollegeRunMoveActivity", "RunningActivity"})
_RESUMED_LINE = re.compile(r"^\s*(?:mResumedActivity|topResumedActivity)\s*[:=]")
_HISTORY_LINE = re.compile(r"^\s*\*?\s*Hist\s+#\d+:")


def _running_activity(activity: str) -> bool:
    if activity.startswith("."):
        activity = PACKAGE + activity
    return (activity.startswith(PACKAGE + ".")
            and activity.rsplit(".", 1)[-1] in _RUNNING_ACTIVITY_NAMES)


def _live_record(line: str, details: str = "") -> tuple[str, str]:
    """Read a current ActivityRecord, excluding detached/finishing records.

    Android keeps references such as mLastPausedActivity after their task has
    finished. Callers must first establish that this line is a current Hist
    entry or a resumed declaration; an ActivityRecord string alone is no proof.
    """
    match = re.search(r"ActivityRecord\{([^}\n]*)\}", line)
    if match is None:
        return "", ""
    record = match[1]
    task = re.search(r"\bt(-?\d+)\b", record)
    if task is None or int(task[1]) < 0 or re.search(r"(?:^|\s)f(?:\s|$)", record):
        return "", ""
    if re.search(r"\b(?:mState|state)\s*=\s*(?:DESTROYED|DESTROYING)\b"
                 r"|\b(?:mFinishing|finishing|mDestroying|destroyed)\s*=\s*true\b",
                 line + "\n" + details):
        return "", ""
    component = re.search(r"\s([\w.]+)/([\w.$]+)(?:\s|$)", record)
    if component is None:
        return "", ""
    package, activity = component.groups()
    return package, package + activity if activity.startswith(".") else activity


def _current_records(text: str):
    """Yield only live task history and current resumed activity declarations."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not (_HISTORY_LINE.match(line) or _RESUMED_LINE.match(line)):
            continue
        details = []
        if _HISTORY_LINE.match(line):
            indent = len(line) - len(line.lstrip())
            for following in lines[index + 1:]:
                if following.strip() and len(following) - len(following.lstrip()) <= indent:
                    break
                details.append(following)
        package, activity = _live_record(line, "\n".join(details))
        if package:
            yield line, package, activity


def _resumed(text: str) -> tuple[str, str]:
    for line, package, activity in _current_records(text):
        if _RESUMED_LINE.match(line):
            return package, activity
    return "", ""


def _running_in_stack(text: str) -> bool:
    return any(package == PACKAGE and _running_activity(activity)
               for _, package, activity in _current_records(text))


@dataclass(frozen=True)
class Selector:
    resource_id: str | None
    text: str | None = None
    container_id: str | None = None
    class_name: str | None = None
    password: bool | None = None
    content_desc: str | None = None


def _id(name: str) -> str:
    return PACKAGE + ":id/" + name


SELECTORS: dict[str, Selector] = {
    "sports_entry": Selector(_id("ll_sports_account")),
    "phone_entry": Selector(_id("login_entrance_tv_phone"), "手机号登录"),
    "navigation_me": Selector(_id("navigation_me"), content_desc="我的"),
    "navigation_school": Selector(_id("navigation_school")),
    "sports_number": Selector(_id("tv_sports_no")),
    "settings_entry": Selector(_id("layout_me_item_setting")),
    "settings_title": Selector(_id("titlebar_tv_title"), "设置"),
    "logout_entry": Selector(_id("setting_item_exit_login"), "退出登录",
                             class_name="android.widget.TextView"),
    "logout_title": Selector("android:id/alertTitle", "退出登录"),
    "logout_confirm": Selector("android:id/button2", "退出"),
    "logout_cancel": Selector("android:id/button1", "取消"),
    "promotion_close": Selector(_id("iv_close"), class_name="android.widget.ImageView"),
}
FORM_PROFILES: dict[str, dict] = {
    "sports": {
        "activity": PACKAGE + ".ui.login.sportsno.SportsNoLoginActivity",
        "title": Selector(_id("titlebar_tv_title"), "运动号登录"),
        "username": Selector(_id("edit_text"), container_id=_id("et_sports_no"),
                             class_name="android.widget.EditText", password=False),
        "password": Selector(_id("edit_text"), container_id=_id("et_sports_pwd"),
                             class_name="android.widget.EditText", password=True),
        "submit": Selector(_id("tv_login"), "登录"),
    },
}


class LoginAttention(RuntimeError):
    """An intentionally generic message; never contains credentials or adb output."""

    def __init__(self, message: str, code: str = "needs_attention", action: str = ""):
        self.code, self.action = code, action
        super().__init__(message)


@dataclass
class Snapshot:
    activity: str
    root: ET.Element
    state: str
    version: app_compat.AppVersion | None = None


def _result(state: str, message: str, *, account_fingerprint: str | None = None,
            code: str | None = None, action: str = "") -> dict:
    return {"state": state, "message": message, "account_fingerprint": account_fingerprint,
            "code": code or state, "action": action}


def _layout_signature(root: ET.Element) -> str:
    """Only a process-local digest; UI content is never written to disk.

    Changes to node identity, hierarchy, enabled state or bounds invalidate the
    observed layout. Editable content is deliberately excluded from the digest.
    """
    fields = ("package", "resource-id", "class", "bounds", "enabled", "clickable",
              "password", "focused", "content-desc")
    def shape(node):
        values = [node.get(key, "") for key in fields]
        # Text labels are relevant to supported selectors; user-entered content
        # and the account number are never used as cached compatibility data.
        if node.get("class") != "android.widget.EditText" and node.get("resource-id") != _id("tv_sports_no"):
            values.append(node.get("text", ""))
        return [node.tag, values, [shape(child) for child in node]]
    return hashlib.sha256(json.dumps(shape(root), ensure_ascii=True).encode("ascii")).hexdigest()


def _find(root: ET.Element, selector: Selector) -> list[ET.Element]:
    scopes = [root]
    if selector.container_id is not None:
        scopes = [node for node in root.iter("node")
                  if node.get("package") == PACKAGE
                  and node.get("resource-id") == selector.container_id]
        if len(scopes) != 1:
            return []
    return [node for scope in scopes for node in scope.iter("node")
            if node.get("package") == PACKAGE
            and (selector.resource_id is None or node.get("resource-id") == selector.resource_id)
            and (selector.text is None or node.get("text") == selector.text)
            and (selector.class_name is None or node.get("class") == selector.class_name)
            and (selector.password is None
                 or node.get("password") == str(selector.password).lower())
            and (selector.content_desc is None
                 or node.get("content-desc") == selector.content_desc)]


def _profiles(root: ET.Element) -> list[tuple[str, dict]]:
    return [(name, profile) for name, profile in FORM_PROFILES.items()
            if len(_find(root, profile["title"])) == 1]


def _nodes(root: ET.Element, key: str) -> list[ET.Element]:
    selector = SELECTORS.get(key)
    if selector is None:
        profiles = _profiles(root)
        if len(profiles) != 1:
            return []
        selector = profiles[0][1].get(key)
    return [] if not isinstance(selector, Selector) else _find(root, selector)


def _unique(root: ET.Element, key: str, *, actionable: bool = False) -> ET.Element:
    nodes = _nodes(root, key)
    if len(nodes) != 1:
        raise LoginAttention("登录控件缺失或重复，请本人处理当前页面。")
    node = nodes[0]
    if actionable and node.get("enabled") != "true":
        raise LoginAttention("登录控件暂不可操作，请本人处理当前页面。")
    return node


def _center(node: ET.Element) -> tuple[int, int]:
    match = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", node.get("bounds", ""))
    if not match:
        raise LoginAttention("登录控件的位置尚未核验，请本人处理当前页面。")
    left, top, right, bottom = map(int, match.groups())
    if left >= right or top >= bottom:
        raise LoginAttention("登录控件的位置尚未核验，请本人处理当前页面。")
    return (left + right) // 2, (top + bottom) // 2


def _manual_text(root: ET.Element) -> bool:
    """Do not infer authorization from a pre-existing consent checkbox."""
    blocked = ("隐私政策提示", "个人信息保护", "请阅读并同意以下条款", "请先阅读并同意",
               "图形验证码", "滑动验证", "安全验证", "短信验证码", "输入验证码",
               "密码错误", "密码不正确", "账号或密码", "登录失败", "操作频繁", "账号异常")
    texts = [node.get("text", "") for node in root.iter("node")]
    return any(fragment in text for text in texts for fragment in blocked)


def _promotion_overlay(root: ET.Element) -> bool:
    """Only the six-node, empty-label image promotion observed on this build.

    Structural scaffolding, exact control identities, coordinates and enabled
    flags must all agree. A generic ImageView X or an advertisement image alone
    never authorizes a click. Consent/verification takes precedence in classify.
    """
    if root.tag != "hierarchy" or len(root) != 1:
        return False
    frame = ("android.widget.FrameLayout", "false", "[0,48][720,1232]")
    expected = [
        ("", *frame), ("", *frame), ("android:id/content", *frame),
        (_id("cl_dialog_background"), "android.view.ViewGroup", "false", "[0,48][720,1232]"),
        (_id("iv_close"), "android.widget.ImageView", "true", "[624,240][688,304]"),
        (_id("iv_picture"), "android.widget.ImageView", "true", "[40,320][680,960]"),
    ]
    nodes = list(root.iter("node"))
    if len(nodes) != len(expected):
        return False
    for current, (resource_id, class_name, clickable, bounds) in zip(nodes, expected):
        if (current.get("package") != PACKAGE or current.get("resource-id", "") != resource_id
                or current.get("class") != class_name or current.get("clickable") != clickable
                or current.get("bounds") != bounds or current.get("enabled") != "true"
                or current.get("text", "") or current.get("content-desc", "")):
            return False
    return (all(list(nodes[index]) == [nodes[index + 1]] for index in range(3))
            and list(nodes[3]) == nodes[4:] and not list(nodes[4]) and not list(nodes[5]))


def classify(activity: str, root: ET.Element) -> str:
    """Classify only exact supported screens; never identify login by process alone."""
    if _running_activity(activity):
        return "running"
    if _manual_text(root):
        return "manual"
    if activity == HOME_ACTIVITY and _promotion_overlay(root):
        return "promotion_overlay"
    if campus_popups.classify_popup(activity, root) is not None:
        return "notice_overlay"
    if activity == SETTINGS_ACTIVITY and _logout_dialog(root):
        return "logout_confirmation"
    if campus_popups.has_visible_modal(root):
        return "manual"
    if activity == TARGET_ACTIVITY:
        return "target"
    if activity == HOME_ACTIVITY:
        if (len(_nodes(root, "navigation_me")) == 1
                and len(_nodes(root, "navigation_school")) == 1
                and not _nodes(root, "username") and not _nodes(root, "password")):
            return "home"
        return "unknown"
    if activity == SETTINGS_ACTIVITY:
        if _logout_dialog(root):
            return "logout_confirmation"
        if len(_nodes(root, "settings_title")) == 1:
            # A partially matching dialog is never an ordinary settings page.
            if any(node.get("resource-id", "").startswith("android:id/button")
                   or node.get("resource-id") == "android:id/alertTitle"
                   for node in root.iter("node")):
                return "unknown"
            return "settings"
        return "unknown"
    profiles = _profiles(root)
    if len(profiles) == 1 and activity == profiles[0][1]["activity"]:
        if (len(_nodes(root, "username")) == 1 and len(_nodes(root, "password")) == 1
                and len(_nodes(root, "submit")) == 1):
            return "form"
    if activity in ENTRY_ACTIVITIES:
        entries = _nodes(root, "sports_entry")
        if (len(entries) == 1 and len(_nodes(root, "phone_entry")) == 1
                and sum(node.get("package") == PACKAGE and node.get("text") == "运动号登录"
                        for node in entries[0].iter("node")) == 1):
            return "entry"
    return "unknown"


def _logout_dialog(root: ET.Element) -> bool:
    """The app uses negative=Exit, positive=Cancel; never infer by position."""
    return all(len(_nodes(root, key)) == 1
               and sum(node.get("resource-id") == SELECTORS[key].resource_id
                       for node in root.iter("node")) == 1
               for key in ("logout_title", "logout_confirm", "logout_cancel"))


def _input_script(value: str) -> bytes:
    """One input argument per ASCII character avoids Android's literal-%s rewrite.

    No secret is passed in host argv. Single quotes, shell metacharacters and
    percent signs are quoted by shlex. Control/Unicode input is rejected before
    any UI action, because stock Android input cannot represent it reliably.
    """
    if not isinstance(value, str) or not value or len(value) > 256:
        raise LoginAttention("保存的登录内容格式不适合自动填写，请本人登录。")
    if any(ord(char) < 32 or ord(char) > 126 for char in value):
        raise LoginAttention("登录内容含当前输入方式不能准确填写的字符，请本人登录。")
    lines = ["input keycombination 113 29", "input keyevent KEYCODE_DEL"]
    lines.extend("input text " + shlex.quote("%s" if char == " " else char) for char in value)
    lines.append("exit")
    return ("\n".join(lines) + "\n").encode("ascii")


def _other_locks(base: Path) -> None:
    if (base / "campus-replay.lock").exists():
        raise LoginAttention("已有回放会话，请先处理该会话再登录。")
    path = base / "oneclick-run.lock"
    if path.exists():
        try:
            owner = int(path.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            raise LoginAttention("已有未处理的运行锁，请先处理原窗口。") from None
        if owner != os.getpid():
            raise LoginAttention("已有运行任务，请先处理原窗口。")


def _read_only_command(args: tuple[str, ...], stdin: bytes | None = None) -> bool:
    return (stdin is None and args[:1] == ("shell",) and (
        args[1:2] in {("getprop",), ("dumpsys",)}
        or args[1:3] == ("wm", "size")
        or args[1:] == ("-tt", "uiautomator", "dump", "/dev/tty")))


class _AdbClient:
    def __init__(self, base: Path, serial: str, expected_avd: str,
                 cancelled: Callable[[], bool], *, read_only_mode: bool = False):
        self.base = base
        self.serial = serial
        self.expected_avd = expected_avd
        self.cancelled = cancelled
        self.read_only_mode = read_only_mode
        if not re.fullmatch(r"emulator-\d+", serial) or not expected_avd:
            raise LoginAttention("模拟器标识尚未核验，请从对应实例入口操作。")
        try:
            settings = json.loads((base / "local_setup.json").read_text(encoding="utf-8-sig"))
            sdk = Path(settings["sdk_root"])
            if settings.get("avd_name") != expected_avd:
                raise ValueError()
            if f"emulator-{int(settings['console_port'])}" != serial:
                raise ValueError()
        except (OSError, ValueError, TypeError, KeyError):
            raise LoginAttention("模拟器本地配置尚未核验，请从对应实例入口操作。") from None
        self.adb = sdk / "platform-tools" / ("adb.exe" if os.name == "nt" else "adb")
        if not self.adb.is_file():
            raise LoginAttention("安卓连接组件不可用，请先打开对应模拟器。")

    def _check_cancel(self) -> None:
        if self.cancelled():
            raise LoginAttention("已取消自动登录。")
        _other_locks(self.base)

    def _call(self, *args: str, stdin: bytes | None = None, timeout: float = 12) -> bytes:
        self._check_cancel()
        transport = importlib.import_module("android_connection")
        read_only = _read_only_command(args, stdin)
        if self.read_only_mode and not read_only:
            raise LoginAttention("只读检查不会修改应用页面或账号。", "read_only_violation")
        try:
            return transport.execute(self.adb, self.serial, args,
                                     expected_avd=self.expected_avd, timeout=timeout,
                                     read_only=read_only, input_data=stdin,
                                     cancelled=self.cancelled)
        except transport.ConnectionError as exc:
            raise LoginAttention(exc.message, exc.code,
                                 "请查看此实例的连接状态；不会重发登录或切换操作。") from None

    def _identity(self, *, allow_unverified: bool = False) -> app_compat.AppVersion:
        name = self._call("shell", "getprop", "ro.boot.qemu.avd_name").decode("utf-8", "replace").strip()
        if name != self.expected_avd:
            raise LoginAttention("模拟器身份与所选实例不符，已停止自动登录。", "identity_mismatch")
        version = app_compat.inspect_package_version(self._call)
        if not allow_unverified:
            try:
                app_compat.require_verified(version)
            except app_compat.CompatibilityError as exc:
                raise LoginAttention(str(exc), exc.code, version.action) from None
        return version

    def _activity(self) -> str:
        text = self._call("shell", "dumpsys", "activity", "activities").decode("utf-8", "replace")
        package, activity = _resumed(text)
        return activity if package == PACKAGE else ""

    def prepare_foreground(self) -> None:
        """Open the ordinary entry point once, preserving any existing run/task.

        The complete activity stack is checked before bringing a background app
        forward. Unknown pages already inside this app are left untouched.
        """
        self._identity()
        text = self._call("shell", "dumpsys", "activity", "activities").decode("utf-8", "replace")
        package, activity = _resumed(text)
        if _running_in_stack(text):
            raise LoginAttention("应用仍有跑步页面，请先本人处理当前记录。")
        if package == PACKAGE:
            if _running_activity(activity):
                raise LoginAttention("应用已有跑步页面，请先本人处理当前记录。")
            return
        if not package:
            raise LoginAttention("当前前台页面尚未确认，请本人检查对应模拟器。")
        if _running_in_stack(text):
            raise LoginAttention("应用后台仍有跑步页面，请先本人处理当前记录。")
        # Recheck identity and the entire stack immediately before the one launch.
        self._identity()
        text = self._call("shell", "dumpsys", "activity", "activities").decode("utf-8", "replace")
        if _resumed(text) != (package, activity) or _running_in_stack(text):
            raise LoginAttention("模拟器页面已变化或后台有跑步记录，已停止自动登录。")
        self._call("shell", "am", "start", "-W", "-n",
                   PACKAGE + "/.ui.splash.StartPageActivity", timeout=25)
        for _ in range(20):
            self._identity()
            text = self._call("shell", "dumpsys", "activity", "activities").decode("utf-8", "replace")
            current_package, current_activity = _resumed(text)
            if _running_in_stack(text):
                raise LoginAttention("应用已有跑步页面，请先本人处理当前记录。")
            if current_package == PACKAGE and current_activity != START_ACTIVITY:
                return
            time.sleep(0.5)
        raise LoginAttention("应用尚未进入已核验页面，请本人检查对应模拟器。")

    def _read_layout(self) -> ET.Element:
        try:
            with ui_sampling.sample(self.base, self.serial, timeout=25, cancelled=self.cancelled):
                raw = self._call("shell", "-tt", "uiautomator", "dump", "/dev/tty", timeout=12)
        except ui_sampling.SamplingBusy:
            raise LoginAttention("此模拟器的页面正在读取，请稍后重新检查；连接未被判定为断开。",
                                 "page_busy") from None
        match = re.search(rb"<hierarchy\b.*?</hierarchy>", raw, flags=re.DOTALL)
        if match:
            try:
                return ET.fromstring(match[0])
            except ET.ParseError:
                pass
        raise LoginAttention("页面内容暂未完整读到，模拟器仍可能已连接。请稍后重新检查。",
                             "page_unreadable", "等待页面稳定后重新检查。")

    def snapshot(self, *, read_only: bool = False) -> Snapshot:
        for attempt in range(2):
            version = self._identity(allow_unverified=True) if read_only else self._identity()
            if isinstance(version, app_compat.AppVersion) and version.state in {"not_installed", "unreadable"}:
                raise LoginAttention(version.message, "app_version_" + version.state, version.action)
            activity = self._activity()
            if not activity:
                raise LoginAttention("应用当前未在前台，连接正常；请先打开天天跳绳再检查当前页面。",
                                     "app_not_foreground")
            try:
                root = self._read_layout()
                if self._activity() != activity:
                    raise LoginAttention("应用正在切换页面，已暂停操作并等待页面稳定。", "page_changed")
            except LoginAttention as exc:
                if attempt == 0 and exc.code in {"page_unreadable", "page_changed", "command_timeout", "ui_busy", "page_busy"}:
                    time.sleep(0.3)
                    continue
                raise
            latest = self._identity(allow_unverified=True) if read_only else self._identity()
            if isinstance(version, app_compat.AppVersion) and latest != version:
                raise LoginAttention("检查期间应用版本发生变化，请重新检查兼容性。", "app_version_changed")
            return Snapshot(activity, root, classify(activity, root),
                            version if isinstance(version, app_compat.AppVersion) else None)
        raise LoginAttention("页面暂未稳定，请稍后重新检查。", "page_unreadable")

    def _guard(self, snapshot: Snapshot) -> None:
        self._identity()
        text = self._call("shell", "dumpsys", "activity", "activities").decode("utf-8", "replace")
        if _running_in_stack(text):
            raise LoginAttention("应用仍有跑步页面，请先本人处理当前记录。")
        if _resumed(text) != (PACKAGE, snapshot.activity):
            raise LoginAttention("登录页面已变化，请本人处理当前页面。")
        fresh = self._read_layout()
        if (self._activity() != snapshot.activity
                or classify(snapshot.activity, fresh) != snapshot.state
                or _layout_signature(fresh) != _layout_signature(snapshot.root)):
            raise LoginAttention("当前页面布局已变化，已停止此次点击或填写，请重新检查。", "layout_changed")

    def tap(self, snapshot: Snapshot, key: str) -> None:
        node = _unique(snapshot.root, key, actionable=True)
        x, y = _center(node)
        self._guard(snapshot)
        self._call("shell", "input", "tap", str(x), str(y))

    def tap_notice(self, snapshot: Snapshot, action: dict) -> None:
        if self.read_only_mode or not getattr(self, "allow_popup_automation", False):
            raise LoginAttention("本次只检查页面，不处理通知。", "observation_action_blocked")
        matched = campus_popups.classify_popup(snapshot.activity, snapshot.root)
        if (matched is None or matched != action or _manual_text(snapshot.root)
                or _running_activity(snapshot.activity)):
            raise LoginAttention("通知内容或按钮已变化，未点击。", "notice_changed")
        self._guard(snapshot)
        x, y = action["center"]
        self._call("shell", "input", "tap", str(x), str(y))

    def return_from_target(self, snapshot: Snapshot) -> None:
        if (self.read_only_mode or not getattr(self, "allow_popup_automation", False)
                or snapshot.activity != TARGET_ACTIVITY or snapshot.state != "target"):
            raise LoginAttention("本次不返回目标设置页。", "observation_action_blocked")
        self._guard(snapshot)
        self._call("shell", "input", "keyevent", "KEYCODE_BACK")

    def swipe(self, snapshot: Snapshot, direction: str) -> None:
        """Bounded scrolling on the exact display size observed for this app."""
        if direction not in {"top", "down"}:
            raise LoginAttention("页面滚动方向尚未核验。")
        self._guard(snapshot)
        size = self._call("shell", "wm", "size").decode("utf-8", "replace")
        dimensions = re.findall(r"(?:Physical|Override) size:\s*(\d+)x(\d+)", size)
        if not dimensions or dimensions[-1] != ("720", "1280"):
            raise LoginAttention("当前画面尺寸与已核验配置不同，请本人处理对应页面。")
        self._guard(snapshot)
        y1, y2 = (400, 1030) if direction == "top" else (1030, 380)
        self._call("shell", "input", "swipe", "360", str(y1), "360", str(y2), "500")

    def fill(self, snapshot: Snapshot, key: str, value: str) -> None:
        node = _unique(snapshot.root, key, actionable=True)
        if node.get("focused") != "true" or node.get("class") != "android.widget.EditText":
            raise LoginAttention("登录输入框未取得焦点，请本人处理当前页面。")
        if key == "password":
            try:
                use_unicode = unicode_input.requires_unicode(value)
            except unicode_input.InputError:
                raise LoginAttention("密码内容格式不适合自动填写，请检查控制字符或长度。", "input_invalid") from None
            if use_unicode:
                if (self.read_only_mode or snapshot.state != "form"
                        or snapshot.activity != FORM_PROFILES["sports"]["activity"]
                        or node.get("password") != "true"):
                    raise LoginAttention("当前密码输入框尚未核验，已停止填写。", "input_target_unverified")
                username = _unique(snapshot.root, "username").get("text", "")
                self._guard(snapshot)
                try:
                    with ui_sampling.sample(self.base, self.serial, timeout=25, cancelled=self.cancelled):
                        unicode_input.fill(self.base, self._call, username, value,
                                           guard=lambda: self._guard(snapshot))
                except unicode_input.InputError:
                    raise LoginAttention("全角字符填写未获准确确认，已停止；请检查当前页面，不会重发或提交。",
                                         "unicode_input_unconfirmed") from None
                except ui_sampling.SamplingBusy:
                    raise LoginAttention("此模拟器的页面正在读取，请稍后检查；此次未提交登录。", "page_busy") from None
                return
        script = _input_script(value)
        self._guard(snapshot)
        self._call("shell", "-T", stdin=script, timeout=max(15, len(value) * 2))

    def prepare_password_input(self, value: str) -> None:
        try:
            if unicode_input.requires_unicode(value):
                if self.read_only_mode:
                    raise LoginAttention("只读检查不会准备密码填写。", "read_only_violation")
                self._identity()
                unicode_input.prepare(self.base, self._call)
        except unicode_input.InputError:
            raise LoginAttention("全角字符输入组件尚未准备好，未填写密码；请检查组件后重试。",
                                 "unicode_input_unavailable") from None


def _normal_snapshot(client: _AdbClient) -> Snapshot:
    snapshot = client.snapshot()
    if getattr(client, "allow_popup_automation", False):
        return _drain_benign_popups(client, snapshot)
    return snapshot


def _drain_benign_popups(client: _AdbClient, current: Snapshot) -> Snapshot:
    """Handle bounded known notices, never repeat a click after a lost reply."""
    if (not getattr(client, "allow_popup_automation", False)
            or getattr(client, "read_only_mode", False)):
        return current
    seen = getattr(client, "handled_popup_fingerprints", None)
    if seen is None:
        seen = client.handled_popup_fingerprints = set()
    while current.state not in {"manual", "running"}:
        image_ad = current.state == "promotion_overlay" and _promotion_overlay(current.root)
        action = None if image_ad else campus_popups.classify_popup(current.activity, current.root)
        if not image_ad and action is None:
            return current
        if isinstance(current.version, app_compat.AppVersion):
            try:
                app_compat.require_verified(current.version)
            except app_compat.CompatibilityError as exc:
                raise LoginAttention(str(exc), exc.code) from None
        else:
            raise LoginAttention("通知所在应用版本尚未核验，未点击。", "app_version_unverified")
        fingerprint = "image-ad:" + _layout_signature(current.root) if image_ad else action["fingerprint"]
        if fingerprint in seen:
            raise LoginAttention("通知仍在原处，已停止重复点击，请查看对应窗口。",
                                 "promotion_close_unconfirmed" if image_ad else "notice_close_unconfirmed")
        if len(seen) >= 4:
            raise LoginAttention("连续通知超过本次处理上限，请查看对应窗口。", "notice_limit")
        seen.add(fingerprint)
        try:
            if image_ad:
                client.tap(current, "promotion_close")
            else:
                client.tap_notice(current, action)
        except LoginAttention as exc:
            if exc.code != "operation_uncertain":
                raise
            # This may have succeeded. Observe, never send the action again.
        time.sleep(.4)
        fresh = client.snapshot()
        if image_ad and fresh.state == "promotion_overlay" and _promotion_overlay(fresh.root):
            raise LoginAttention("推广关闭尚未确认，请查看对应窗口；不会重复点击。",
                                 "promotion_close_unconfirmed")
        if action is not None:
            still_visible = campus_popups.classify_popup(fresh.activity, fresh.root)
            if still_visible is not None and still_visible["fingerprint"] == fingerprint:
                raise LoginAttention("通知关闭尚未确认，请查看对应窗口；不会重复点击。",
                                     "notice_close_unconfirmed")
        current = fresh
    return current


def _form(client: _AdbClient) -> Snapshot:
    snapshot = _normal_snapshot(client)
    if snapshot.state != "form":
        raise LoginAttention("登录页面已变化或需要本人验证，已停止自动登录。")
    return snapshot


class _ResultAccountObserver(_AdbClient):
    """Two Home navigation controls only; no login, logout or run operations."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._permitted_input = None
        self.navigation_attempted = False

    def _call(self, *args: str, stdin: bytes | None = None, timeout: float = 12) -> bytes:
        if not _read_only_command(args, stdin):
            if stdin is not None or self._permitted_input != args:
                raise LoginAttention("结果核验只允许查看我的与校园页面，已阻止其他操作。",
                                     "observation_action_blocked")
            # Set before dispatch: an uncertain reply may still have navigated.
            self.navigation_attempted = True
        return super()._call(*args, stdin=stdin, timeout=timeout)

    def tap(self, snapshot: Snapshot, key: str) -> None:
        if key not in {"navigation_me", "navigation_school"} or snapshot.state != "home":
            raise LoginAttention("结果核验只允许在已登录主页查看我的与校园。",
                                 "observation_action_blocked")
        x, y = _center(_unique(snapshot.root, key, actionable=True))
        self._permitted_input = ("shell", "input", "tap", str(x), str(y))
        try:
            super().tap(snapshot, key)
        finally:
            self._permitted_input = None

    def swipe(self, snapshot: Snapshot, direction: str) -> None:
        if direction != "top" or snapshot.state != "home":
            raise LoginAttention("结果核验只允许在我的页面向顶部读取账号标识。",
                                 "observation_action_blocked")
        self._permitted_input = ("shell", "input", "swipe", "360", "400", "360", "1030", "500")
        try:
            super().swipe(snapshot, direction)
        finally:
            self._permitted_input = None

    def fill(self, *args, **kwargs):
        raise LoginAttention("结果核验不会填写或提交登录信息。", "observation_action_blocked")

    def prepare_foreground(self):
        raise LoginAttention("结果核验只检查当前已打开的登录后主页。", "observation_action_blocked")


def _inspect_status_unlocked(base: Path, serial: str, expected_avd: str, *,
                             cancelled: Callable[[], bool] = lambda: False) -> dict:
    """Inspect the current page without navigation, credentials, locks or login.

    No compatibility decisions or account anchors are reused from an earlier
    sample. Identity/version are checked on each observation, so device reboot,
    app upgrade and layout change cannot retain an earlier action permission.
    """
    version = None
    result = {"state": "needs_attention", "code": "needs_attention", "message": "",
              "action": "", "version": None, "login_state": "unknown",
              "capabilities": {}, "account_fingerprint": None,
              "read_only": True, "automatic_actions_allowed": False}
    try:
        client = _AdbClient(Path(base).resolve(), serial, expected_avd, cancelled,
                            read_only_mode=True)
        version = client._identity(allow_unverified=True)
        result["version"] = version.as_dict()
        if version.state in {"not_installed", "unreadable"}:
            result.update(code="app_version_" + version.state,
                          message=version.message, action=version.action)
            return result
        snapshot = client.snapshot(read_only=True)
        if snapshot.version != version:
            raise LoginAttention("检查期间应用版本发生变化，请重新检查。", "app_version_changed")
        stack = client._call("shell", "dumpsys", "activity", "activities").decode("utf-8", "replace")
        if _resumed(stack) != (PACKAGE, snapshot.activity):
            raise LoginAttention("检查期间前台页面已变化，请重新检查。", "page_changed")
        state = snapshot.state
        background_run = _running_in_stack(stack)
        if background_run:
            state = "running"
        result["login_state"] = {"home": "logged_in_page", "entry": "login_required",
                                 "form": "login_required", "manual": "manual_verification",
                                 "running": "running", "target": "target_page"}.get(state, "unknown")
        matches = _nodes(snapshot.root, "sports_number")
        if state == "home" and len(matches) == 1:
            match = re.fullmatch(r"运动号\s*[:：]\s*([0-9]{1,32})", matches[0].get("text", ""))
            if match:
                result["account_fingerprint"] = app_compat.account_fingerprint(serial, expected_avd, match[1])
                result["login_state"] = "logged_in"
        result["capabilities"] = {
            "home_navigation_observed": state == "home",
            "sports_password_form_observed": state == "form",
            "visible_account_anchor": result["account_fingerprint"] is not None,
            "manual_verification_required": state == "manual",
            "layout_observed": state != "unknown",
            "live_run_in_activity_stack": background_run,
            "promotion_overlay_observed": state == "promotion_overlay",
            "ordinary_notice_observed": state == "notice_overlay",
        }
        result["automatic_actions_allowed"] = version.automatic_actions_allowed and state not in {"manual", "running", "unknown", "promotion_overlay", "notice_overlay"}
        result["state"] = "observed"
        result["code"] = "app_version_" + version.state if not version.automatic_actions_allowed else "status_observed"
        if not version.automatic_actions_allowed:
            result.update(message=version.message + (" 图片推广遮挡，尚未确认登录；本次未点击。"
                          if state == "promotion_overlay" else " 已只读检查当前页面，未执行自动操作。"), action=version.action)
        elif state == "promotion_overlay":
            result.update(code="promotion_overlay", message="图片推广遮挡，连接正常，尚未确认登录；本次未点击。",
                          action="请先关闭图片推广后重新检查。")
        elif state == "notice_overlay":
            result.update(code="notice_overlay", message="普通校园通知遮挡当前页面；本次只读检查未点击。",
                          action="正常登录或运行入口会按已授权规则处理此通知。")
        elif state == "manual":
            result.update(message="模拟器已连接；当前页面需要本人确认协议或完成验证。",
                          action="请在此模拟器处理当前提示后重新检查。")
        elif state in {"entry", "form"}:
            result.update(message="模拟器已连接，应用版本已核验；当前需要登录。",
                          action="可使用对应实例的登录入口；本次只读检查未填写或提交。")
        elif state == "home":
            result.update(message="模拟器已连接，当前已显示登录后主页。" + (
                " 已从当前页面核验账号标识。" if result["account_fingerprint"] else " 当前页面未显示可核对的账号标识。"))
        elif state == "running":
            result.update(message="模拟器已连接，应用当前显示跑步页面；本次未操作。",
                          action="请先处理现有记录。")
        else:
            result.update(message="模拟器已连接；当前页面尚不能完整判断登录状态。",
                          action="请在模拟器查看当前页面后重新检查。")
        return result
    except LoginAttention as exc:
        result.update(code=exc.code, message=str(exc), action=exc.action)
    except Exception:
        result.update(code="status_unavailable", message="只读状态检查暂未完成，请稍后重新检查。")
    return result


@contextmanager
def _inspection_lock(base: Path, lock_token: str | None = None):
    """No foreign lock removal and no implicit reuse of another same-PID thread."""
    lock = base / "login.lock"
    _other_locks(base)
    if lock_token is not None:
        try:
            saved = json.loads(lock.read_text(encoding="ascii"))
            if (saved.get("pid") != os.getpid() or not isinstance(lock_token, str)
                    or not re.fullmatch(r"[0-9a-f]{32}", lock_token)
                    or not secrets.compare_digest(saved.get("token", ""), lock_token)):
                raise ValueError()
        except (OSError, TypeError, ValueError):
            raise LoginAttention("状态检查未取得本实例的操作锁，请等待当前操作结束。", "instance_busy") from None
        yield
        return
    token = secrets.token_hex(16)
    owned = None
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        info = os.fstat(descriptor)
        owned = (info.st_dev, info.st_ino)
        with os.fdopen(descriptor, "w", encoding="ascii") as stream:
            json.dump({"pid": os.getpid(), "token": token}, stream)
        _other_locks(base)
        yield
    except FileExistsError:
        raise LoginAttention("本实例已有登录或状态检查操作，请等待完成后重新检查。", "instance_busy") from None
    finally:
        if owned is not None:
            try:
                info = lock.lstat()
                content = json.loads(lock.read_text(encoding="ascii"))
                if (owned == (info.st_dev, info.st_ino) and content.get("pid") == os.getpid()
                        and secrets.compare_digest(content.get("token", ""), token)):
                    lock.unlink()
            except (OSError, TypeError, ValueError):
                pass


def inspect_status(base: Path, serial: str, expected_avd: str, *,
                   cancelled: Callable[[], bool] = lambda: False,
                   lock_token: str | None = None) -> dict:
    """Read-only, mutually exclusive inspection; never navigates or logs in.

    An in-process manager may supply the exact token of its already held
    login.lock. The CLI and other callers acquire their own exclusive lock.
    """
    try:
        base = Path(base).resolve()
        with _inspection_lock(base, lock_token):
            return _inspect_status_unlocked(base, serial, expected_avd, cancelled=cancelled)
    except LoginAttention as exc:
        return {**_result("needs_attention", str(exc), code=exc.code, action=exc.action),
                "version": None, "login_state": "unknown", "capabilities": {},
                "read_only": True, "automatic_actions_allowed": False}
    except (OSError, ValueError, TypeError):
        return {**_result("needs_attention", "本实例目录或配置暂不可用，状态检查未完成。",
                          code="status_unavailable", action="请从管理器的对应实例入口重新检查。"),
                "version": None, "login_state": "unknown", "capabilities": {},
                "read_only": True, "automatic_actions_allowed": False}


def observe_result_account(base: Path, serial: str, expected_avd: str, *,
                           expected_fingerprint: str, lock_token: str | None = None,
                           cancelled: Callable[[], bool] = lambda: False) -> dict:
    """Match the original account, then return to School without entering login.

    This deliberately separate API permits only observed Home navigation. The
    ordinary inspect_status and --inspect-only entry remain completely passive.
    """
    client = None
    result = {"state": "needs_attention", "code": "account_observation_unavailable",
              "message": "", "action": "", "account_fingerprint": None,
              "observational_navigation": False, "navigation_attempted": False,
              "returned_to_school": False, "read_only": True, "version": None}
    try:
        if not isinstance(expected_fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_fingerprint):
            raise LoginAttention("原报告缺少可核对的账号标识，不能自动归因。",
                                 "account_anchor_missing", "请本人核实原报告；不会为旧记录补造账号证明。")
        base = Path(base).resolve()
        with _inspection_lock(base, lock_token):
            client = _ResultAccountObserver(base, serial, expected_avd, cancelled)
            version = client._identity()
            result["version"] = version.as_dict()
            stack = client._call("shell", "dumpsys", "activity", "activities").decode("utf-8", "replace")
            if _running_in_stack(stack):
                raise LoginAttention("应用仍有跑步页面，结果核验未操作当前记录。", "active_run")
            if _resumed(stack) != (PACKAGE, HOME_ACTIVITY):
                raise LoginAttention("请先打开已登录的我的或校园主页，再重新核验原报告。", "app_not_home")
            current = client.snapshot()
            if current.state == "promotion_overlay":
                raise LoginAttention("图片推广遮挡，尚未核验账号；结果核验不会关闭推广。",
                                     "promotion_overlay", "请本人关闭图片推广后重新核验。")
            if current.state != "home":
                raise LoginAttention("当前页面尚不能核验账号，请本人查看对应模拟器。", "app_not_home")
            current, visible_number = _home_account(client, current)
            anchor = app_compat.account_fingerprint(serial, expected_avd, visible_number)
            if anchor is None or not secrets.compare_digest(anchor, expected_fingerprint):
                raise LoginAttention("当前账号与原报告账号不一致，已停止核验；不会自动切换账号。",
                                     "account_mismatch", "请本人核实当前账号与原报告。")
            _return_school(client, current)
            stack = client._call("shell", "dumpsys", "activity", "activities").decode("utf-8", "replace")
            if _running_in_stack(stack) or _resumed(stack) != (PACKAGE, HOME_ACTIVITY):
                raise LoginAttention("返回校园时页面发生变化，原报告尚不能归因。", "page_changed")
            result.update(state="observed", code="account_observed", account_fingerprint=anchor,
                          returned_to_school=True, message="已核对原报告账号并返回校园页，未登录或开始新任务。")
    except LoginAttention as exc:
        result.update(code=exc.code, message=str(exc), action=exc.action)
    except (OSError, ValueError, TypeError):
        result.update(code="account_observation_unavailable",
                      message="本实例目录、配置或页面暂不可用，账号核验未完成。",
                      action="请从管理器的对应实例入口重新检查。")
    except Exception:
        result.update(message="原报告账号核验暂未完成，请查看当前模拟器页面后重试。")
    finally:
        attempted = bool(client is not None and client.navigation_attempted)
        result.update(navigation_attempted=attempted, observational_navigation=attempted,
                      read_only=not attempted)
    return result


def _load_credentials(base: Path):
    store = importlib.import_module("credential_store")
    return store.load_credentials(base)


def _home_snapshot(client: _AdbClient) -> Snapshot:
    current = _normal_snapshot(client)
    if current.state != "home":
        raise LoginAttention("当前页面无法核验账号，请本人处理对应窗口。")
    return current


def _home_account(client: _AdbClient, current: Snapshot) -> tuple[Snapshot, str]:
    """Read the ordinary visible sports number in memory, never in a result/log."""
    if current.state != "home":
        raise LoginAttention("当前页面无法核验账号，请本人处理对应窗口。")
    if not _nodes(current.root, "sports_number"):
        client.tap(current, "navigation_me")
        time.sleep(0.4)
        current = _home_snapshot(client)
    for attempt in range(4):
        matches = _nodes(current.root, "sports_number")
        if matches:
            number = _unique(current.root, "sports_number").get("text", "")
            match = re.fullmatch(r"运动号\s*[:：]\s*([0-9]+)", number)
            if match is None:
                raise LoginAttention("当前账号标识格式尚未核验，请本人检查我的页面。")
            return current, match.group(1)
        if attempt < 3:
            client.swipe(current, "top")
            time.sleep(0.4)
            current = _home_snapshot(client)
    raise LoginAttention("无法读取当前账号，请本人将我的页面滚动到顶部后重试。")


def _return_school(client: _AdbClient, current: Snapshot) -> None:
    client.tap(current, "navigation_school")
    time.sleep(0.4)
    _home_snapshot(client)


def prepare_campus_notices(base: Path, serial: str, expected_avd: str, *,
                           cancelled: Callable[[], bool] = lambda: False):
    """Normal-start preparation only: dismiss known notices, never log in/start."""
    with _inspection_lock(Path(base).resolve()):
        client = _AdbClient(Path(base).resolve(), serial, expected_avd, cancelled)
        client.allow_popup_automation = True
        current = _normal_snapshot(client)
        if current.state != "home":
            raise LoginAttention("通知处理后尚未确认校园主页；未登录或开始运动。", "campus_not_ready")
        return current.root


def _clickable(root: ET.Element, key: str) -> ET.Element:
    node = _unique(root, key, actionable=True)
    if node.get("clickable") != "true":
        raise LoginAttention("切换账号控件暂不可操作，请本人处理当前页面。")
    return node


def _switch_out(client: _AdbClient, current: Snapshot) -> Snapshot:
    """Navigate only the observed Settings -> Logout -> exact native confirmation."""
    for attempt in range(4):
        matches = _nodes(current.root, "settings_entry")
        if matches:
            row = _clickable(current.root, "settings_entry")
            if sum(node.get("package") == PACKAGE and node.get("text") == "设置"
                   for node in row.iter("node")) != 1:
                raise LoginAttention("设置入口与已核验页面不同，请本人处理对应窗口。")
            client.tap(current, "settings_entry")
            time.sleep(0.4)
            current = client.snapshot()
            break
        if attempt < 3:
            client.swipe(current, "down")
            time.sleep(0.4)
            current = _home_snapshot(client)
    else:
        raise LoginAttention("未找到已核验的设置入口，请本人打开设置后重试。")
    for attempt in range(4):
        if current.state != "settings":
            raise LoginAttention("设置页面与已核验页面不同，已停止切换账号。")
        if _nodes(current.root, "logout_entry"):
            _clickable(current.root, "logout_entry")
            client.tap(current, "logout_entry")
            time.sleep(0.4)
            current = client.snapshot()
            break
        if attempt < 3:
            client.swipe(current, "down")
            time.sleep(0.4)
            current = client.snapshot()
    else:
        raise LoginAttention("未找到已核验的退出登录入口，请本人处理设置页面。")
    if current.state != "logout_confirmation" or current.activity != SETTINGS_ACTIVITY:
        raise LoginAttention("退出确认框与已核验页面不同，已停止切换账号。")
    _unique(current.root, "logout_title")
    _clickable(current.root, "logout_confirm")
    _clickable(current.root, "logout_cancel")
    client.tap(current, "logout_confirm")
    for _ in range(8):
        time.sleep(0.5)
        # Some versions finish their task after logout. Reopen only the ordinary
        # launcher entry, with the same identity and background-run guards.
        client.prepare_foreground()
        current = client.snapshot()
        if current.state in {"entry", "form"}:
            return current
        if current.activity != START_ACTIVITY:
            break
    raise LoginAttention("退出后尚未进入已核验的登录页面，请本人检查对应窗口。")


def _assert_selected_credentials(base: Path, credentials: dict) -> None:
    store = importlib.import_module("credential_store")
    try:
        store.assert_credentials_current(base, credentials)
    except store.CredentialStoreError:
        raise LoginAttention("所选账号或共享资料已经变化，已停止此次切换或提交；请重新核对目标。",
                             "account_selection_changed") from None


def ensure_login(base: Path, serial: str, expected_avd: str, *,
                 allow_submit: bool = True, force_switch: bool = False,
                 cancelled: Callable[[], bool] = lambda: False) -> dict:
    """Verify the selected account, optionally switch, and submit at most once."""
    base = Path(base).resolve()
    lock = base / "login.lock"
    token = secrets.token_hex(16)
    owned = False
    try:
        _other_locks(base)
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        owned = True
        with os.fdopen(descriptor, "w", encoding="ascii") as stream:
            json.dump({"pid": os.getpid(), "token": token}, stream)
        _other_locks(base)
        client = _AdbClient(base, serial, expected_avd, cancelled)
        client.allow_popup_automation = bool(allow_submit)
        client.prepare_foreground()
        initial = _normal_snapshot(client)
        if initial.state == "promotion_overlay":
            if not allow_submit:
                return _result("needs_manual", "图片推广遮挡，尚未确认登录；本次仅检查，未关闭推广。",
                               code="promotion_overlay", action="请本人关闭图片推广后重新检查。")
        if initial.state == "running":
            return _result("needs_manual", "应用已有跑步页面，请先本人处理当前记录。")
        if initial.state == "target":
            if not allow_submit:
                return _result("needs_manual", "当前是跑步目标设置页，本次仅检查，未返回。")
            try:
                client.return_from_target(initial)
            except LoginAttention as exc:
                if exc.code != "operation_uncertain":
                    raise
            time.sleep(.4)
            initial = _normal_snapshot(client)
            if initial.state != "home":
                return _result("needs_manual", "返回校园主页尚未确认，未重复返回或开始跑步。", code="target_return_unconfirmed")
        if initial.state == "manual":
            return _result("needs_manual", "当前页面需要本人确认协议、登录或完成验证。")
        if initial.state not in {"home", "form", "entry"}:
            return _result("unknown", "当前页面尚未核验，请先查看遮挡或返回已登录的校园主页；此次未填写或切换账号。")
        store = importlib.import_module("credential_store")
        if store.is_current_account(base):
            if initial.state != "home":
                return _result("needs_manual", "当前使用已登录账号模式，请先在此模拟器手动完成登录。")
            current, actual = _home_account(client, initial)
            _return_school(client, current)
            return _result("already_logged_in", "已确认使用此模拟器当前登录的账号，已返回校园页。",
                           account_fingerprint=app_compat.account_fingerprint(serial, expected_avd, actual))
        credentials = _load_credentials(base)
        if credentials is None:
            if store.credentials_present(base):
                return _result("unconfigured", "尚未选择目标账号，请在管理器选择或新增账号后重试。")
            if initial.state == "home":
                return _result("already_logged_in", "应用已在已核验的登录后主页；未选择保存的账号。")
            return _result("unconfigured", "尚未为此实例保存登录信息，请先在管理器配置。")
        try:
            credentials = dict(credentials)
            username, password = credentials["username"].strip(), credentials["password"]
        except (KeyError, TypeError, AttributeError):
            return _result("needs_manual", "保存的登录信息不可用，请在管理器重新配置。")
        # Validate both fields before any navigation, focus or clearing action.
        _input_script(username)
        try:
            if not unicode_input.requires_unicode(password):
                _input_script(password)
        except unicode_input.InputError:
            raise LoginAttention("密码内容含不支持的控制字符或长度不合适，请检查保存内容。", "input_invalid") from None
        if re.fullmatch(r"[0-9]+", username) is None:
            return _result("needs_manual", "保存的运动号格式不可用于账号核验，请在管理器重新配置。")
        if credentials.get("login_type", "sports") != "sports":
            return _result("needs_manual", "当前自动登录仅支持运动号密码方式，请本人处理其他登录方式。")
        _assert_selected_credentials(base, credentials)
        if initial.state == "home":
            current, actual = _home_account(client, initial)
            if actual == username:
                _return_school(client, current)
                return _result("already_logged_in", "当前登录账号与所选账号一致，已返回校园页。",
                               account_fingerprint=app_compat.account_fingerprint(serial, expected_avd, actual))
            if not force_switch or not allow_submit:
                return _result("needs_manual", "当前登录账号与所选账号不同，请在管理器点击切换并登录。")
            if unicode_input.requires_unicode(password):
                client.prepare_password_input(password)
            _assert_selected_credentials(base, credentials)
            initial = _switch_out(client, current)
        if not allow_submit:
            return _result("needs_manual", "已识别账号密码登录页面；此次仅检查，未填写或提交。")
        if unicode_input.requires_unicode(password):
            client.prepare_password_input(password)
        _assert_selected_credentials(base, credentials)
        if initial.state == "entry":
            current = _normal_snapshot(client)
            if current.state != "entry":
                raise LoginAttention("登录页面已变化，请本人处理当前页面。")
            client.tap(current, "sports_entry")
            time.sleep(0.6)
        current = _form(client)
        client.tap(current, "username")
        current = _form(client)
        client.fill(current, "username", username)
        current = _form(client)
        if _unique(current.root, "username").get("text", "") != username:
            raise LoginAttention("账号未能准确填写，请本人处理当前登录页面。")
        client.tap(current, "password")
        current = _form(client)
        if _unique(current.root, "username").get("text", "") != username:
            raise LoginAttention("账号输入框已变化，已停止自动登录。")
        if _unique(current.root, "password").get("password") != "true":
            raise LoginAttention("密码输入框未通过核验，已停止自动登录。")
        client.fill(current, "password", password)
        current = _form(client)
        if _unique(current.root, "username").get("text", "") != username:
            raise LoginAttention("账号输入框已变化，已停止自动登录。")
        password_node = _unique(current.root, "password")
        if (password_node.get("password") != "true"
                or len(password_node.get("text", "")) != unicode_input.masked_length(password)):
            raise LoginAttention("密码输入框未通过核验，请本人处理当前页面。")
        _assert_selected_credentials(base, credentials)
        client.tap(current, "submit")  # The sole allowed login submission.
        for _ in range(8):
            time.sleep(0.6)
            current = _normal_snapshot(client)
            if current.state == "home":
                current, actual = _home_account(client, current)
                if actual != username:
                    return _result("needs_manual", "登录后的账号与所选账号不一致，已停止后续任务。")
                _return_school(client, current)
                return _result("logged_in", "已通过正常账号密码界面登录并核对所选账号。",
                               account_fingerprint=app_compat.account_fingerprint(serial, expected_avd, actual))
            if current.state in {"manual", "running"}:
                break
            if current.state not in {"form", "entry"}:
                break
        return _result("needs_manual", "已提交一次登录；请本人检查结果或完成额外验证，不会自动重试。")
    except FileExistsError:
        return _result("needs_manual", "已有登录操作或未处理的登录锁，请先检查原窗口。")
    except LoginAttention as exc:
        return _result("needs_manual", str(exc), code=exc.code, action=exc.action)
    except Exception:
        # Never surface exceptions from credential decryption, UI text, or adb.
        return _result("unknown", "自动登录未完成，请本人检查对应窗口或重新配置登录信息。")
    finally:
        if owned:
            try:
                if json.loads(lock.read_text(encoding="ascii")).get("token") == token:
                    lock.unlink()
            except (OSError, ValueError, TypeError, AttributeError):
                pass


def main() -> int:
    parser = argparse.ArgumentParser(description="通过正常应用界面完成一次账号密码登录。")
    parser.add_argument("--base", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--serial")
    parser.add_argument("--avd")
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--inspect-only", action="store_true",
                        help="只读检查当前页面和版本，不导航、不读取凭据、不登录")
    parser.add_argument("--switch-account", action="store_true",
                        help="若当前账号不同，通过正常退出确认后登录所选账号")
    args = parser.parse_args()
    try:
        settings = json.loads((args.base / "local_setup.json").read_text(encoding="utf-8-sig"))
        serial = args.serial or f"emulator-{int(settings['console_port'])}"
        avd = args.avd or settings["avd_name"]
    except (OSError, ValueError, TypeError, KeyError):
        print(json.dumps(_result("unknown", "无法确认本实例配置，请从管理器操作。"), ensure_ascii=False))
        return 1
    if args.inspect_only:
        result = inspect_status(args.base, serial, avd)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result["state"] == "observed" else 1
    result = ensure_login(args.base, serial, avd, allow_submit=not args.check_only,
                          force_switch=args.switch_account)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["state"] in {"logged_in", "already_logged_in"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
