"""Pure recognition of ordinary campus notices, never a click executor.

The caller must establish device/version ownership, take a fresh UI sample,
compare the returned fingerprint, and issue at most one selected action.
Legal consent, permissions, authentication and native exercise controls are
outside these rules. Import and classification perform no I/O.
"""
from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET


PACKAGE = "com.gkid.crazyrope"
ALLOWED_ACTIVITIES = frozenset({
    PACKAGE + ".ui.home.HomeActivity",
    PACKAGE + ".ui.login.OneKeyLoginActivity",
    PACKAGE + ".ui.login.LogInEntranceActivity",
    PACKAGE + ".ui.login.sportsno.SportsNoLoginActivity",
})
_CONTAINERS = frozenset({
    "android:id/parentPanel", PACKAGE + ":id/dialog_container",
    PACKAGE + ":id/dialog_root", PACKAGE + ":id/cl_dialog_background",
    PACKAGE + ":id/layout_dialog", PACKAGE + ":id/popup_container",
})
_TITLES = frozenset({
    "校园跑通知", "开启校园跑啦", "阳光跑已开启", "校园运动通知",
    "校园活动通知", "活动通知", "温馨提示",
})
_AD_TITLES = frozenset({"广告", "广告推荐", "广告推广", "活动推广"})
_DOMAIN_MARKERS = ("校园跑", "阳光跑", "校园运动", "校园活动")
_DISMISS = ("关闭", "跳过", "取消", "稍后再说", "以后再说", "暂不开启", "我知道了", "知道了")
_AD_DISMISS = ("关闭", "跳过", "取消", "稍后", "稍后再说", "以后再说")
_ENTER = ("进入校园", "前往校园", "去看看")
_DANGEROUS = (
    "隐私", "协议", "条款", "个人信息", "授权", "权限", "允许", "验证码", "滑动验证",
    "安全验证", "登录失败", "登录验证", "密码", "账号异常", "账户异常", "实名",
    "人脸", "支付", "付款", "购买", "付费", "扣费", "订阅", "充值", "退款", "银行卡",
    "删除", "清除数据", "注销", "退出登录", "解除绑定", "绑定手机", "安装", "下载应用",
    "开始跑步", "开始运动", "立即开跑", "开始校园跑", "开始阳光跑", "结束运动",
    "结束跑步", "结束户外跑", "保存记录", "保存运动", "继续运动", "继续跑步", "继续跑",
    "忽略之前", "执行命令", "输入口令", "ignoreprevious", "systemprompt",
)
_BOUNDS = re.compile(r"\[([0-9]+),([0-9]+)\]\[([0-9]+),([0-9]+)\]\Z")


def _text(value):
    return "".join(value.split()).strip("!！。.:：") if isinstance(value, str) else ""


def _bounds(node):
    raw = node.get("bounds", "")
    if not isinstance(raw, str) or len(raw) > 40:
        return None
    match = _BOUNDS.fullmatch(raw)
    if match is None:
        return None
    left, top, right, bottom = map(int, match.groups())
    return ((left, top, right, bottom)
            if 0 <= left < right <= 720 and 0 <= top < bottom <= 1280 else None)


def _visible(node):
    return node.get("enabled") == "true" and node.get("visible-to-user", "true") == "true"


def _within(inner, outer):
    return (outer[0] <= inner[0] < inner[2] <= outer[2]
            and outer[1] <= inner[1] < inner[3] <= outer[3])


def _modal(node, *, obstruction=False):
    if ((not obstruction and node.get("package") not in {PACKAGE, "android"})
            or node.get("visible-to-user", "true") != "true"
            or (not obstruction and not _visible(node))):
        return False
    bounds = _bounds(node)
    if bounds is None:
        return False
    if node.get("class") == "android.app.Dialog":
        return True
    # A known, contained dialog panel is required; the hierarchy or a normal
    # full-screen application content container never counts as a modal.
    return (node.get("resource-id") in _CONTAINERS
            and node.get("class") in {"android.view.ViewGroup", "android.widget.FrameLayout",
                                       "android.widget.LinearLayout"}
            and (obstruction or (bounds[3] - bounds[1] <= 1000
                                 and (bounds[2] - bounds[0]) * (bounds[3] - bounds[1]) < 720 * 1280 * .9)))


def _target(node, modal, parents, modal_bounds):
    current = node
    chosen = None
    while current is not None and current is not modal:
        if not _visible(current) or current.get("package") not in {PACKAGE, "android"}:
            return None
        if chosen is None and current.get("clickable") == "true":
            bounds = _bounds(current)
            if (bounds is None or not _within(bounds, modal_bounds)
                    or bounds[3] - bounds[1] > 160 or bounds[2] - bounds[0] > 640
                    or current.get("checkable", "false") == "true"
                    or current.get("class") not in {"android.widget.Button", "android.widget.TextView",
                                                    "android.widget.ImageButton", "android.widget.ImageView",
                                                    "android.widget.FrameLayout", "android.widget.LinearLayout",
                                                    "android.view.ViewGroup"}):
                return None
            # The eventual tap belongs to the unique small enabled control,
            # never to a clickable background or to the complete modal.
            chosen = current
        current = parents.get(current)
    return chosen if current is modal else None


def _recognize_modal(activity, modal, parents):
    nodes = list(modal.iter("node"))
    if any(node.get("class") in {"android.widget.EditText", "android.webkit.WebView"}
           or node.get("password") == "true" for node in nodes):
        return None
    modal_bounds = _bounds(modal)
    texts = [_text(node.get("text", "")) for node in nodes if _visible_in_tree(node, parents)]
    titles = sorted({text for text in texts if text in _TITLES | _AD_TITLES})
    if len(titles) != 1:
        return None
    title = titles[0]
    advertisement = title in _AD_TITLES
    if not advertisement and not any(marker in "".join(texts) for marker in _DOMAIN_MARKERS):
        return None
    dismiss = _AD_DISMISS if advertisement else _DISMISS
    choices = dismiss if advertisement else dismiss + _ENTER
    buttons = {}
    for node in nodes:
        label = _text(node.get("text", "")) or _text(node.get("content-desc", ""))
        if label not in choices or not _visible_in_tree(node, parents):
            continue
        control = _target(node, modal, parents, modal_bounds)
        if control is not None:
            buttons.setdefault(label, {})[id(control)] = control
    if any(len(matches) > 1 for matches in buttons.values()):
        return None
    label = next((label for label in dismiss if label in buttons), None)
    if label is None:
        # A campus-entry action is allowed only for the specific availability
        # notice. Generic "温馨提示" plus "去看看" could lead anywhere.
        if advertisement or title not in {"开启校园跑啦", "阳光跑已开启", "校园跑通知"}:
            return None
        label = next((label for label in _ENTER if label in buttons), None)
    if label is None:
        return None
    control = next(iter(buttons[label].values()))
    bounds = _bounds(control)
    kind = "ad_dismiss" if advertisement else "notice_dismiss" if label in dismiss else "campus_entry_notice"
    expected = {"activity": activity, "container_class": modal.get("class", ""),
                "container_id": modal.get("resource-id", ""), "container_bounds": modal_bounds,
                "title": title, "target_class": control.get("class", ""),
                "target_bounds": bounds, "screen_size": (720, 1280)}
    fingerprint_data = {"kind": kind, "label": label, "expected": expected,
                        "resource_id": control.get("resource-id", "")}
    fingerprint = hashlib.sha256(json.dumps(fingerprint_data, ensure_ascii=False,
                                            sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return {"kind": kind, "center": ((bounds[0] + bounds[2]) // 2, (bounds[1] + bounds[3]) // 2),
            "resource_id": control.get("resource-id", ""), "text": label,
            "fingerprint": fingerprint, "expected": expected}


def classify_popup(activity, root):
    """Return one recognized modal action or None, without any side effects.

    This is a rule recognizer, not permission to handle every unseen popup.
    There must be exactly one matching modal. Screen-wide consent, permissions
    and dangerous controls take precedence even if a harmless button is present.
    """
    if not isinstance(activity, str) or activity not in ALLOWED_ACTIVITIES or not isinstance(root, ET.Element):
        return None
    nodes = list(root.iter("node"))
    if not 1 <= len(nodes) <= 4096:
        return None
    for node in nodes:
        combined = _text(node.get("text", "")) + _text(node.get("content-desc", ""))
        if any(marker in combined.lower() for marker in _DANGEROUS):
            return None
        if node.get("package", PACKAGE) not in {PACKAGE, "android"}:
            return None
    parents = {child: parent for parent in root.iter() for child in parent}
    modals = [node for node in nodes if _modal(node) and _visible_in_tree(node, parents)]
    # Nested candidate panels inside one dialog are represented by the
    # innermost modal only. Two independent dialogs remain ambiguous.
    candidates = [node for node in modals if not any(other is not node and node in _ancestors(other, parents)
                                                    for other in modals)]
    if len(candidates) != 1:
        return None
    return _recognize_modal(activity, candidates[0], parents)


def _visible_in_tree(node, parents, *, obstruction=False):
    for current in (node, *_ancestors(node, parents)):
        if current.tag != "node":
            continue
        if current.get("visible-to-user", "true") != "true":
            return False
        if not obstruction and not _visible(current):
            return False
    return True


def has_visible_modal(root):
    """Report modal obstruction only; never authorize consent or any action.

    Unknown and dangerous dialogs, including foreign/system dialogs, still
    block navigation behind them. A disabled visible dialog is an obstruction;
    a hidden dialog or one below a hidden ancestor is not.
    """
    if not isinstance(root, ET.Element):
        return False
    nodes = list(root.iter("node"))
    parents = {child: parent for parent in root.iter() for child in parent}
    return any(_modal(node, obstruction=True) and _visible_in_tree(node, parents, obstruction=True)
               for node in nodes)


def _ancestors(node, parents):
    result = []
    while node in parents and len(result) <= 64:
        node = parents[node]
        result.append(node)
    return result
