"""Offline login-flow regression tests. No real adb, accounts or credentials."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

import login_helper as helper


P = helper.PACKAGE
SPORTS = P + ".ui.login.sportsno.SportsNoLoginActivity"


def node(parent, name="", text="", **attrs):
    values = {"package": P, "resource-id": helper._id(name) if name else "", "text": text,
              "enabled": "true", "clickable": "true", "class": "android.widget.TextView",
              "bounds": "[10,20][110,60]", "password": "false", "focused": "false"}
    values.update(attrs)
    return ET.SubElement(parent, "node", values)


def form(username="", password="", focused=""):
    root = ET.Element("hierarchy")
    node(root, "titlebar_tv_title", "运动号登录")
    first = node(root, "et_sports_no")
    node(first, "edit_text", username, **{"class": "android.widget.EditText",
                                         "focused": str(focused == "username").lower()})
    second = node(root, "et_sports_pwd")
    node(second, "edit_text", password, **{"class": "android.widget.EditText", "password": "true",
                                          "focused": str(focused == "password").lower()})
    node(root, "tv_login", "登录")
    # These are ImageViews in the actual UI, not reliable checkbox state.
    node(root, "iv_privacy_check", checked="false", selected="false")
    node(root, "tv_privacy", "我已阅读并同意《用户协议》《隐私政策》")
    return root


def entry():
    root = ET.Element("hierarchy")
    row = node(root, "ll_sports_account")
    node(row, text="运动号登录")
    node(root, "login_entrance_tv_phone", "手机号登录")
    return root


def home(number=None, me=False, settings=False):
    root = ET.Element("hierarchy")
    node(root, "navigation_me", **{"content-desc": "我的", "clickable": str(not me).lower()})
    node(root, "navigation_school", **{"content-desc": "校园", "clickable": str(me).lower()})
    node(root, "navigation_bar_item_small_label_view" if me else "navigation_bar_item_large_label_view", "校园")
    if number is not None:
        node(root, "tv_sports_no", "运动号：" + number)
    if settings:
        parent = node(root, "layout_me_item_setting")
        node(parent, text="设置", clickable="false")
    return root


def settings(logout=False):
    root = ET.Element("hierarchy")
    node(root, "titlebar_tv_title", "设置")
    if logout:
        node(root, "setting_item_exit_login", "退出登录")
    return root


def logout_dialog():
    root = ET.Element("hierarchy")
    node(root, text="退出登录", **{"resource-id": "android:id/alertTitle"})
    node(root, text="退出", **{"resource-id": "android:id/button2"})
    node(root, text="取消", **{"resource-id": "android:id/button1"})
    node(root, text="是否退出 private-display-name 的账号？")
    return root


def home_stack_with_old_run(old_reference="mLastPausedActivity"):
    """Real dumpsys layout: only Home remains in Hist; old run is detached."""
    return ("ACTIVITY MANAGER ACTIVITIES (dumpsys activity activities)\n"
            "Display #0 (activities from top to bottom):\n"
            "  * Task{home-task #18 type=standard A=10202:" + P + "}\n"
            "    topResumedActivity=ActivityRecord{home u0 " + P
            + "/.ui.home.HomeActivity t18}\n"
            "    * Hist #0: ActivityRecord{home u0 " + P + "/.ui.home.HomeActivity t18}\n"
            "      packageName=" + P + " processName=" + P + "\n"
            "      mState=RESUMED\n"
            "    " + old_reference + ": ActivityRecord{ec188f0 u0 " + P
            + "/.ui.run.RunOutsideActivity t-1 f}}\n"
            "    mResumedActivity: ActivityRecord{home u0 " + P + "/.ui.home.HomeActivity t18}\n")


class ActivityStackTests(unittest.TestCase):
    def test_current_home_ignores_expired_last_paused_run(self):
        text = home_stack_with_old_run()
        self.assertFalse(helper._running_in_stack(text))
        self.assertEqual(helper._resumed(text), (P, helper.HOME_ACTIVITY))

    def test_non_history_references_do_not_create_a_current_run(self):
        for key in ("mLastPausedActivity", "mLastStoppedActivity", "mLastNoHistoryActivity"):
            with self.subTest(key=key):
                text = home_stack_with_old_run(key).replace("t-1 f}}", "t18}}")
                self.assertFalse(helper._running_in_stack(text))

    def test_live_paused_background_run_in_task_hist_still_blocks(self):
        text = home_stack_with_old_run() + (
            "  * Task{run-task #15 type=standard A=10202:" + P + "}\n"
            "    * Hist #1: ActivityRecord{run u0 " + P + "/.ui.run.RunOutsideActivity t15}\n"
            "      packageName=" + P + " processName=" + P + "\n"
            "      mState=PAUSED\n")
        self.assertTrue(helper._running_in_stack(text))

    def test_detached_finishing_and_destroyed_hist_entries_do_not_block(self):
        variants = (("t-1", ""), ("t15 f", ""), ("t15", "mFinishing=true"),
                    ("t15", "mState=DESTROYED"), ("t15", "state=DESTROYING"))
        for flags, detail in variants:
            with self.subTest(flags=flags, detail=detail):
                text = home_stack_with_old_run() + (
                    "  * Task{run-task #15 type=standard A=10202:" + P + "}\n"
                    "    * Hist #0: ActivityRecord{run u0 " + P
                    + "/.ui.run.RunOutsideActivity " + flags + "}\n"
                    "      " + detail + "\n")
                self.assertFalse(helper._running_in_stack(text))

    def test_valid_resumed_run_blocks_without_requiring_hist(self):
        for name in ("RunOutsideActivity", "CollegeRunMoveActivity", "RunningActivity"):
            for key in ("topResumedActivity=", "mResumedActivity: "):
                with self.subTest(name=name, key=key):
                    text = "  " + key + "ActivityRecord{run u0 " + P + "/.ui.run." + name + " t15}\n"
                    self.assertTrue(helper._running_in_stack(text))

    def test_expired_resumed_record_is_ignored_before_valid_home(self):
        text = ("topResumedActivity=ActivityRecord{run u0 " + P
                + "/.ui.run.RunOutsideActivity t-1 f}\n" + home_stack_with_old_run())
        self.assertEqual(helper._resumed(text), (P, helper.HOME_ACTIVITY))
        self.assertFalse(helper._running_in_stack(text))

    def test_target_screen_is_distinct_from_active_running(self):
        self.assertFalse(helper._running_activity(helper.TARGET_ACTIVITY))
        self.assertEqual(helper.classify(helper.TARGET_ACTIVITY, ET.Element("hierarchy")), "target")
        text = ("    * Hist #0: ActivityRecord{target u0 " + P
                + "/.ui.run.RunOutsideTargetActivity t15}\n")
        self.assertFalse(helper._running_in_stack(text))

    def test_activity_names_are_exact_and_package_scoped(self):
        for activity in (P + ".ui.run.RunOutsideActivityOther", P + ".ui.run.SomeRunningActivity",
                         "other.app.ui.run.RunOutsideActivity"):
            self.assertFalse(helper._running_activity(activity))


class FakeClient:
    initial = "form"
    result = "home"
    made = []
    current_number = "123456789"
    submitted_number = None
    logout_next = "entry"
    missing_number = False
    missing_settings = False
    missing_logout = False
    mutate_dialog = None

    def __init__(self, base, serial, avd, cancelled):
        self.base, self.serial, self.avd = base, serial, avd
        self.stage = self.initial
        self.username = "saved-old-name"
        self.password = ""
        self.focused = ""
        self.actions = []
        self.submissions = 0
        self.me = False
        self.number = self.current_number
        self.at_top = True
        self.settings_visible = False
        self.logout_visible = False
        type(self).made.append(self)

    def snapshot(self):
        if self.stage == "form":
            root, activity = form(self.username, self.password, self.focused), SPORTS
        elif self.stage == "entry":
            root, activity = entry(), helper.ENTRY_ACTIVITY
        elif self.stage == "home":
            number = self.number if self.me and self.at_top and not self.missing_number else None
            root = home(number, me=self.me,
                        settings=self.me and self.settings_visible and not self.missing_settings)
            activity = helper.HOME_ACTIVITY
        elif self.stage == "settings":
            root = settings(self.logout_visible and not self.missing_logout)
            activity = helper.SETTINGS_ACTIVITY
        elif self.stage == "logout_confirmation":
            root, activity = logout_dialog(), helper.SETTINGS_ACTIVITY
            if self.mutate_dialog:
                type(self).mutate_dialog(root)
        elif self.stage == "manual":
            root = ET.Element("hierarchy")
            node(root, text="请阅读并同意以下条款")
            node(root, "tv_confirm", "同意并继续")
            activity = P + ".ui.login.LogInEntranceActivity"
        elif self.stage == "running":
            root, activity = ET.Element("hierarchy"), P + ".ui.run.RunOutsideActivity"
        elif self.stage == "target":
            root, activity = ET.Element("hierarchy"), helper.TARGET_ACTIVITY
        else:
            root, activity = ET.Element("hierarchy"), P + ".ui.UnknownActivity"
        return helper.Snapshot(activity, root, helper.classify(activity, root))

    def prepare_foreground(self):
        if self.stage in {"launcher_with_background_run", "running"}:
            raise helper.LoginAttention("应用已有跑步页面，请先本人处理当前记录。")
        if self.stage == "launcher":
            self.actions.append(("launch", "start_entry"))
            self.stage = "entry"

    def return_from_target(self, snapshot):
        if snapshot.state != "target":
            raise helper.LoginAttention("Synthetic target changed")
        self.actions.append(("back", "target"))
        self.stage = "home"

    def tap(self, snapshot, key):
        helper._unique(snapshot.root, key, actionable=True)
        self.actions.append(("tap", key))
        if key == "sports_entry":
            self.stage = "form"
        elif key == "submit":
            self.submissions += 1
            self.stage = self.result
            self.number = self.submitted_number if self.submitted_number is not None else self.username
            self.me = False
            self.at_top = True
        elif key == "navigation_me":
            self.me = True
        elif key == "navigation_school":
            self.me = False
        elif key == "settings_entry":
            self.stage = "settings"
        elif key == "logout_entry":
            self.stage = "logout_confirmation"
        elif key == "logout_confirm":
            self.stage = self.logout_next
        else:
            self.focused = key

    def swipe(self, snapshot, direction):
        self.actions.append(("swipe", direction))
        if self.stage == "home":
            self.at_top = direction == "top"
            self.settings_visible = direction == "down"
        elif self.stage == "settings":
            self.logout_visible = True

    def fill(self, snapshot, key, value):
        if key == "password":
            helper.unicode_input.validate_password(value)
        else:
            helper._input_script(value)
        if helper._unique(snapshot.root, key).get("focused") != "true":
            raise helper.LoginAttention("输入框未聚焦。")
        self.actions.append(("fill", key))
        if key == "username":
            self.username = value
        else:
            self.password = "●" * helper.unicode_input.masked_length(value)

    def prepare_password_input(self, value):
        helper.unicode_input.validate_password(value)


class LoginTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.credentials = {"username": "123456789", "password": "T%st p'a\"ss$(x)!",
                            "login_type": "sports", "account_id": "synthetic-profile-id"}
        FakeClient.initial = "form"
        FakeClient.result = "home"
        FakeClient.made.clear()
        FakeClient.current_number = "123456789"
        FakeClient.submitted_number = None
        FakeClient.logout_next = "entry"
        FakeClient.missing_number = FakeClient.missing_settings = FakeClient.missing_logout = False
        FakeClient.mutate_dialog = None
        self.client = mock.patch.object(helper, "_AdbClient", FakeClient)
        self.loaded = mock.patch.object(helper, "_load_credentials", return_value=self.credentials)
        self.sleep = mock.patch.object(helper.time, "sleep")
        # These legacy login-flow cases explicitly exercise saved-target mode.
        # New vaults now default to current-session mode, tested separately.
        self.saved_mode = mock.patch("credential_store.is_current_account", return_value=False)
        self.client.start()
        self.load = self.loaded.start()
        self.sleep.start()
        self.saved_mode.start()

    def tearDown(self):
        mock.patch.stopall()
        self.temp.cleanup()

    def login(self, **kwargs):
        return helper.ensure_login(self.base, "emulator-10000", "Test_Private_AVD", **kwargs)

    def test_both_observed_entry_activities_require_exact_entry_markers(self):
        for activity in helper.ENTRY_ACTIVITIES:
            with self.subTest(activity=activity):
                self.assertEqual(helper.classify(activity, entry()), "entry")
                self.assertEqual(helper.classify(activity, ET.Element("hierarchy")), "unknown")

    def test_consent_sheet_takes_precedence_over_either_entry_alias(self):
        for activity in helper.ENTRY_ACTIVITIES:
            root = entry()
            node(root, text="请阅读并同意以下条款")
            node(root, "tv_confirm", "同意并继续")
            self.assertEqual(helper.classify(activity, root), "manual")

    def test_incomplete_password_input_never_submits_login(self):
        fill = FakeClient.fill
        def incomplete(client, snapshot, key, value):
            fill(client, snapshot, key, value)
            if key == "password":
                client.password = client.password[:-1]
        with mock.patch.object(FakeClient, "fill", incomplete):
            result = self.login()
        self.assertEqual(result["state"], "needs_manual")
        self.assertEqual(FakeClient.made[0].submissions, 0)

    def test_scoped_fields_with_same_resource_id(self):
        root = form("account", "●●", "username")
        self.assertEqual(helper._unique(root, "username").get("text"), "account")
        self.assertEqual(helper._unique(root, "password").get("text"), "●●")
        self.assertEqual(helper.classify(SPORTS, root), "form")

    def test_duplicate_or_foreign_fields_are_unknown(self):
        root = form()
        parent = next(n for n in root.iter() if n.get("resource-id") == helper._id("et_sports_no"))
        node(parent, "edit_text", **{"class": "android.widget.EditText"})
        self.assertEqual(helper.classify(SPORTS, root), "unknown")
        root = form()
        helper._unique(root, "username").set("package", "untrusted.app")
        self.assertEqual(helper.classify(SPORTS, root), "unknown")

    def test_exact_activities_and_home_marker_required(self):
        self.assertEqual(helper.classify(SPORTS + "Other", form()), "unknown")
        self.assertEqual(helper.classify(helper.HOME_ACTIVITY, ET.Element("hierarchy")), "unknown")
        self.assertEqual(helper.classify(helper.HOME_ACTIVITY, home()), "home")
        self.assertEqual(helper.classify(helper.ENTRY_ACTIVITY, entry()), "entry")

    def test_entry_requires_matching_sports_label(self):
        root = entry()
        for n in root.iter("node"):
            if n.get("text") == "运动号登录":
                n.set("text", "其他账号登录")
        self.assertEqual(helper.classify(helper.ENTRY_ACTIVITY, root), "unknown")

    def test_ascii_password_shell_round_trip(self):
        value = "".join(chr(c) for c in range(32, 127)) + "%s%s%%s'\"$()`\\"
        script = helper._input_script(value).decode("ascii")
        decoded = []
        for line in script.splitlines()[2:-1]:
            command = shlex.split(line)
            self.assertEqual(command[:2], ["input", "text"])
            self.assertEqual(len(command), 3)
            decoded.append(" " if command[2] == "%s" else command[2])
        self.assertEqual("".join(decoded), value)
        self.assertIn("input keycombination 113 29\ninput keyevent KEYCODE_DEL\n", script)

    def test_non_ascii_and_controls_rejected(self):
        for value in ("", "密码", "pw\nsecond", "pw\r", "pw\x00", "x" * 257, None):
            with self.subTest(value=repr(value)):
                with self.assertRaises(helper.LoginAttention):
                    helper._input_script(value)

    def test_normal_form_submits_once_and_releases_lock(self):
        result = self.login()
        self.assertEqual(result["state"], "logged_in")
        current = FakeClient.made[-1]
        self.assertEqual(current.submissions, 1)
        self.assertEqual(current.username, self.credentials["username"])
        self.assertEqual(current.actions, [("tap", "username"), ("fill", "username"),
                                          ("tap", "password"), ("fill", "password"), ("tap", "submit"),
                                          ("tap", "navigation_me"), ("tap", "navigation_school")])
        self.assertFalse((self.base / "login.lock").exists())

    def test_sports_entry_navigates_only_to_sports(self):
        FakeClient.initial = "entry"
        self.assertEqual(self.login()["state"], "logged_in")
        self.assertEqual(FakeClient.made[-1].actions[0], ("tap", "sports_entry"))

    def test_launcher_opens_entry_then_logs_in_once(self):
        FakeClient.initial = "launcher"
        self.assertEqual(self.login()["state"], "logged_in")
        current = FakeClient.made[-1]
        self.assertEqual(current.actions[:2], [("launch", "start_entry"), ("tap", "sports_entry")])
        self.assertEqual(current.submissions, 1)

    def test_launcher_with_background_run_does_not_launch_or_fill(self):
        FakeClient.initial = "launcher_with_background_run"
        self.assertEqual(self.login()["state"], "needs_manual")
        self.assertEqual(FakeClient.made[-1].actions, [])
        self.load.assert_not_called()

    def test_front_running_does_not_launch_or_fill(self):
        FakeClient.initial = "running"
        self.assertEqual(self.login()["state"], "needs_manual")
        self.assertEqual(FakeClient.made[-1].actions, [])
        self.load.assert_not_called()

    def test_target_returns_once_to_home_and_uses_normal_account_verification(self):
        FakeClient.initial = "target"
        result = self.login()
        self.assertIn(result["state"], {"already_logged_in", "logged_in"})
        self.assertEqual(FakeClient.made[-1].actions[0], ("back", "target"))
        self.assertEqual(FakeClient.made[-1].actions.count(("back", "target")), 1)

    def test_existing_home_without_selected_credentials_preserves_manual_login(self):
        FakeClient.initial = "home"
        self.load.return_value = None
        self.assertEqual(self.login()["state"], "already_logged_in")
        self.load.assert_called_once_with(self.base.resolve())
        self.assertEqual(FakeClient.made[-1].actions, [])

    def test_home_any_tab_uses_stable_navigation_markers(self):
        self.assertEqual(helper.classify(helper.HOME_ACTIVITY, home(me=True)), "home")
        root = home()
        node(root, "navigation_me", **{"content-desc": "我的"})
        self.assertEqual(helper.classify(helper.HOME_ACTIVITY, root), "unknown")

    def test_same_account_never_logs_out_even_if_switch_requested(self):
        FakeClient.initial = "home"
        for forced in (False, True):
            result = self.login(force_switch=forced)
            self.assertEqual(result["state"], "already_logged_in")
            current = FakeClient.made[-1]
            self.assertEqual(current.actions, [("tap", "navigation_me"), ("tap", "navigation_school")])
            self.assertEqual(current.submissions, 0)
            self.assertNotIn(self.credentials["username"], json.dumps(result))

    def test_different_account_default_blocks_without_logout_or_submit(self):
        FakeClient.initial, FakeClient.current_number = "home", "987654321"
        result = self.login()
        self.assertEqual(result["state"], "needs_manual")
        current = FakeClient.made[-1]
        self.assertEqual(current.actions, [("tap", "navigation_me")])
        self.assertEqual(current.submissions, 0)
        self.assertNotIn("987654321", json.dumps(result))

    def test_explicit_switch_uses_exact_logout_then_single_login_and_verification(self):
        FakeClient.initial, FakeClient.current_number = "home", "987654321"
        result = self.login(force_switch=True)
        self.assertEqual(result["state"], "logged_in")
        current = FakeClient.made[-1]
        self.assertEqual(current.actions[:7], [
            ("tap", "navigation_me"), ("swipe", "down"), ("tap", "settings_entry"),
            ("swipe", "down"), ("tap", "logout_entry"), ("tap", "logout_confirm"),
            ("tap", "sports_entry")])
        self.assertEqual(current.actions[-2:], [("tap", "navigation_me"), ("tap", "navigation_school")])
        self.assertEqual(current.submissions, 1)
        self.assertNotIn("private-display-name", json.dumps(result))

    def test_switch_logout_returning_to_launcher_reopens_ordinary_entry(self):
        FakeClient.initial, FakeClient.current_number = "home", "987654321"
        FakeClient.logout_next = "launcher"
        self.assertEqual(self.login(force_switch=True)["state"], "logged_in")
        current = FakeClient.made[-1]
        self.assertEqual(current.actions.count(("launch", "start_entry")), 1)
        self.assertEqual(current.actions.count(("tap", "logout_confirm")), 1)
        self.assertEqual(current.submissions, 1)

    def test_check_only_never_logs_out_even_if_switch_requested(self):
        FakeClient.initial, FakeClient.current_number = "home", "987654321"
        self.assertEqual(self.login(force_switch=True, allow_submit=False)["state"], "needs_manual")
        self.assertEqual(FakeClient.made[-1].actions, [("tap", "navigation_me")])
        self.assertEqual(FakeClient.made[-1].submissions, 0)

    def test_successful_form_returning_wrong_account_is_rejected(self):
        FakeClient.submitted_number = "987654321"
        self.assertEqual(self.login()["state"], "needs_manual")
        current = FakeClient.made[-1]
        self.assertEqual(current.submissions, 1)
        self.assertNotIn(("tap", "navigation_school"), current.actions)
        self.assertNotIn(("tap", "logout_confirm"), current.actions)

    def test_missing_account_marker_scrolls_at_most_three_times_and_refuses(self):
        FakeClient.initial, FakeClient.missing_number = "home", True
        self.assertEqual(self.login(force_switch=True)["state"], "needs_manual")
        current = FakeClient.made[-1]
        self.assertEqual(current.actions.count(("swipe", "top")), 3)
        self.assertNotIn(("tap", "logout_confirm"), current.actions)

    def test_scrolled_my_page_recovers_number_with_bounded_top_gesture(self):
        FakeClient.initial = "home"
        init = FakeClient.__init__
        def scrolled(current, *args):
            init(current, *args)
            current.me, current.at_top = True, False
        with mock.patch.object(FakeClient, "__init__", scrolled):
            self.assertEqual(self.login()["state"], "already_logged_in")
        self.assertEqual(FakeClient.made[-1].actions,
                         [("tap", "navigation_me"), ("swipe", "top"), ("tap", "navigation_school")])

    def test_missing_settings_or_logout_has_bounded_scrolls(self):
        FakeClient.initial, FakeClient.current_number = "home", "987654321"
        for missing in ("missing_settings", "missing_logout"):
            with self.subTest(missing=missing):
                setattr(FakeClient, missing, True)
                self.assertEqual(self.login(force_switch=True)["state"], "needs_manual")
                current = FakeClient.made[-1]
                self.assertLessEqual(current.actions.count(("swipe", "down")), 4)
                self.assertNotIn(("tap", "logout_confirm"), current.actions)
                setattr(FakeClient, missing, False)

    def test_duplicate_account_marker_rejected_without_logout(self):
        FakeClient.initial = "home"
        original = FakeClient.snapshot
        def duplicated(client):
            snap = original(client)
            if helper._nodes(snap.root, "sports_number"):
                node(snap.root, "tv_sports_no", "运动号:987654321")
            return snap
        with mock.patch.object(FakeClient, "snapshot", duplicated):
            self.assertEqual(self.login(force_switch=True)["state"], "needs_manual")
        self.assertNotIn(("tap", "logout_confirm"), FakeClient.made[-1].actions)

    def test_ambiguous_logout_confirmation_is_never_clicked(self):
        FakeClient.initial, FakeClient.current_number = "home", "987654321"
        def duplicate(root):
            node(root, text="退出", **{"resource-id": "android:id/button2"})
        FakeClient.mutate_dialog = duplicate
        self.assertEqual(self.login(force_switch=True)["state"], "needs_manual")
        self.assertNotIn(("tap", "logout_confirm"), FakeClient.made[-1].actions)

    def test_logout_dialog_text_and_android_ids_must_both_match(self):
        FakeClient.initial, FakeClient.current_number = "home", "987654321"
        def swap(root):
            for item in root.iter("node"):
                if item.get("resource-id") == "android:id/button2":
                    item.set("text", "取消")
        FakeClient.mutate_dialog = swap
        self.assertEqual(self.login(force_switch=True)["state"], "needs_manual")
        self.assertNotIn(("tap", "logout_confirm"), FakeClient.made[-1].actions)

    def test_duplicate_dialog_id_with_different_text_is_still_ambiguous(self):
        root = logout_dialog()
        node(root, text="other", **{"resource-id": "android:id/button2"})
        self.assertEqual(helper.classify(helper.SETTINGS_ACTIVITY, root), "unknown")

    def test_disabled_logout_confirmation_is_never_clicked(self):
        FakeClient.initial, FakeClient.current_number = "home", "987654321"
        def disabled(root):
            for item in root.iter("node"):
                if item.get("resource-id") == "android:id/button2":
                    item.set("enabled", "false")
        FakeClient.mutate_dialog = disabled
        self.assertEqual(self.login(force_switch=True)["state"], "needs_manual")
        self.assertNotIn(("tap", "logout_confirm"), FakeClient.made[-1].actions)

    def test_invalid_saved_target_never_exits_current_account(self):
        FakeClient.initial = "home"
        for username, password in (("not-a-number", "password"), ("123456789", "invalid\ncontrol")):
            self.credentials.update(username=username, password=password)
            self.assertEqual(self.login(force_switch=True)["state"], "needs_manual")
            self.assertEqual(FakeClient.made[-1].actions, [])

    def test_target_number_is_stripped_before_verification_and_fill(self):
        self.credentials["username"] = " 123456789 "
        self.assertEqual(self.login()["state"], "logged_in")
        self.assertEqual(FakeClient.made[-1].username, "123456789")

    def test_deleted_target_does_not_fall_back_to_existing_app_session(self):
        FakeClient.initial = "home"
        self.load.return_value = None
        with mock.patch("credential_store.credentials_present", return_value=True):
            result = self.login()
        self.assertEqual(result["state"], "unconfigured")
        self.assertEqual(FakeClient.made[-1].actions, [])
        self.assertEqual(FakeClient.made[-1].submissions, 0)

    def test_explicit_current_session_does_not_load_or_switch_saved_credentials(self):
        FakeClient.initial = "home"
        with mock.patch("credential_store.is_current_account", return_value=True):
            result = self.login(force_switch=True)
        self.assertEqual(result["state"], "already_logged_in")
        self.load.assert_not_called()
        self.assertEqual(FakeClient.made[-1].submissions, 0)
        self.assertFalse(any(action == ("tap", "logout_confirm") for action in FakeClient.made[-1].actions))
        self.assertEqual(FakeClient.made[-1].actions[-1], ("tap", "navigation_school"))

    def test_current_session_without_login_never_fills_saved_password(self):
        for stage in ("form", "entry"):
            FakeClient.initial = stage
            self.load.reset_mock()
            with mock.patch("credential_store.is_current_account", return_value=True):
                result = self.login(force_switch=True)
            self.assertEqual(result["state"], "needs_manual")
            self.load.assert_not_called()
            self.assertEqual(FakeClient.made[-1].actions, [])
            self.assertEqual(FakeClient.made[-1].submissions, 0)

    def test_current_session_unknown_identity_blocks_following_tasks(self):
        FakeClient.initial, FakeClient.missing_number = "home", True
        with mock.patch("credential_store.is_current_account", return_value=True):
            result = self.login()
        self.assertEqual(result["state"], "needs_manual")
        self.load.assert_not_called()
        self.assertEqual(FakeClient.made[-1].submissions, 0)

    def test_no_credentials_does_not_touch_form(self):
        self.load.return_value = None
        self.assertEqual(self.login()["state"], "unconfigured")
        self.assertEqual(FakeClient.made[-1].actions, [])

    def test_check_only_does_not_fill_or_submit(self):
        self.assertEqual(self.login(allow_submit=False)["state"], "needs_manual")
        self.assertEqual(FakeClient.made[-1].actions, [])

    def test_unknown_and_running_do_not_act(self):
        for state, expected in (("unknown", "unknown"), ("running", "needs_manual"), ("manual", "needs_manual")):
            FakeClient.initial = state
            self.assertEqual(self.login()["state"], expected)
            self.assertEqual(FakeClient.made[-1].actions, [])

    def test_unsupported_login_type_does_not_fill(self):
        self.credentials["login_type"] = "phone"
        self.assertEqual(self.login()["state"], "needs_manual")
        self.assertEqual(FakeClient.made[-1].actions, [])

    def test_legacy_credentials_default_to_sports(self):
        del self.credentials["login_type"]
        FakeClient.initial = "entry"
        self.assertEqual(self.login()["state"], "logged_in")

    def test_invalid_password_is_rejected_before_form_action(self):
        self.credentials["password"] = "synthetic\ncontrol"
        self.assertEqual(self.login()["state"], "needs_manual")
        self.assertEqual(FakeClient.made[-1].actions, [])

    def test_unicode_password_keeps_original_characters_and_submits_once(self):
        for password in ("Test-Only！", "  合成测试 e\u0301 😀  "):
            with self.subTest(kind="synthetic unicode"):
                self.credentials["password"] = password
                observed = []
                fill = FakeClient.fill
                def capture(client, snapshot, key, value):
                    if key == "password":
                        observed.append(value)
                    return fill(client, snapshot, key, value)
                with mock.patch.object(FakeClient, "fill", capture):
                    result = self.login()
                self.assertEqual(result["state"], "logged_in")
                self.assertEqual(observed, [password])
                self.assertEqual(FakeClient.made[-1].submissions, 1)
                self.assertNotIn(password, json.dumps(result))

    def test_check_only_with_unicode_never_prepares_or_fills(self):
        self.credentials["password"] = "Synthetic！"
        with mock.patch.object(FakeClient, "prepare_password_input") as prepare:
            result = self.login(allow_submit=False)
        self.assertEqual(result["state"], "needs_manual")
        prepare.assert_not_called()
        self.assertEqual(FakeClient.made[-1].actions, [])

    def test_unicode_component_failure_precedes_logout(self):
        self.credentials["password"] = "Synthetic！"
        FakeClient.initial, FakeClient.current_number = "home", "987654321"
        with mock.patch.object(FakeClient, "prepare_password_input", side_effect=helper.LoginAttention("component unavailable")):
            result = self.login(force_switch=True)
        self.assertEqual(result["state"], "needs_manual")
        self.assertNotIn(("tap", "logout_confirm"), FakeClient.made[-1].actions)

    def test_consent_after_submission_is_never_confirmed(self):
        FakeClient.result = "manual"
        self.assertEqual(self.login()["state"], "needs_manual")
        current = FakeClient.made[-1]
        self.assertEqual(current.submissions, 1)
        self.assertEqual(current.actions[-1], ("tap", "submit"))

    def test_failed_submission_is_not_retried(self):
        FakeClient.result = "form"
        self.assertEqual(self.login()["state"], "needs_manual")
        self.assertEqual(FakeClient.made[-1].submissions, 1)

    def test_other_pid_or_unknown_run_lock_refused(self):
        path = self.base / "oneclick-run.lock"
        for content in (str(os.getpid() + 100000), "not-a-pid"):
            path.write_text(content, encoding="ascii")
            self.assertEqual(self.login()["state"], "needs_manual")
            self.assertFalse((self.base / "login.lock").exists())
        self.assertEqual(FakeClient.made, [])

    def test_current_pid_run_lock_allows_internal_login(self):
        (self.base / "oneclick-run.lock").write_text(str(os.getpid()), encoding="ascii")
        self.assertEqual(self.login()["state"], "logged_in")
        self.assertTrue((self.base / "oneclick-run.lock").exists())

    def test_replay_and_existing_login_locks_are_not_removed(self):
        for name in ("campus-replay.lock", "login.lock"):
            lock = self.base / name
            lock.write_text("owner", encoding="ascii")
            self.assertEqual(self.login()["state"], "needs_manual")
            self.assertEqual(lock.read_text(encoding="ascii"), "owner")
            lock.unlink()

    def test_decryption_exception_never_leaks_secret(self):
        self.load.side_effect = RuntimeError(self.credentials["password"])
        result = self.login()
        self.assertEqual(result["state"], "unknown")
        self.assertNotIn(self.credentials["password"], json.dumps(result))
        self.assertFalse((self.base / "login.lock").exists())


class AdbClientTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        adb = self.base / "sdk" / "platform-tools" / ("adb.exe" if os.name == "nt" else "adb")
        adb.parent.mkdir(parents=True)
        adb.touch()
        (self.base / "local_setup.json").write_text(json.dumps({
            "sdk_root": str(self.base / "sdk"), "avd_name": "Test_Private_AVD", "console_port": 10000}),
            encoding="utf-8")
        self.client = helper._AdbClient(self.base, "emulator-10000", "Test_Private_AVD", lambda: False)

    def tearDown(self):
        self.temp.cleanup()

    def test_credentials_only_in_stdin_and_own_serial(self):
        value = "My%secret '$() password"
        current = helper.Snapshot(SPORTS, form(focused="password"), "form")
        with mock.patch.object(self.client, "_guard"), mock.patch("android_connection.execute", return_value=b"") as run:
            self.client.fill(current, "password", value)
        arguments, kwargs = run.call_args
        self.assertEqual(arguments[1], "emulator-10000")
        self.assertEqual(arguments[2], ("shell", "-T"))
        self.assertNotIn(value, repr(arguments))
        self.assertIsInstance(kwargs["input_data"], bytes)
        self.assertFalse(kwargs["read_only"])

    def test_unicode_password_is_passed_exactly_to_single_use_channel(self):
        value = "  Synthetic！e\u0301😀  "
        current = helper.Snapshot(SPORTS, form(username="123456789", focused="password"), "form")
        with mock.patch.object(self.client, "_guard") as guard, \
             mock.patch.object(helper.unicode_input, "fill") as fill:
            self.client.fill(current, "password", value)
        fill.assert_called_once()
        self.assertEqual(fill.call_args.args[2:], ("123456789", value))
        self.assertEqual(fill.call_args.args[0], self.base)
        self.assertIs(fill.call_args.args[1].__self__, self.client)
        guard.assert_called_once_with(current)

    def test_unicode_rechecks_layout_before_preparing_component(self):
        current = helper.Snapshot(SPORTS, form(username="123456789", focused="password"), "form")
        with mock.patch.object(self.client, "_guard", side_effect=helper.LoginAttention("layout changed")), \
             mock.patch.object(helper.unicode_input, "fill") as fill:
            with self.assertRaises(helper.LoginAttention):
                self.client.fill(current, "password", "Synthetic！")
        fill.assert_not_called()

    def test_unicode_write_uncertainty_is_not_retried_or_echoed(self):
        value = "Synthetic！"
        current = helper.Snapshot(SPORTS, form(username="123456789", focused="password"), "form")
        with mock.patch.object(self.client, "_guard"), \
             mock.patch.object(helper.unicode_input, "fill", side_effect=helper.LoginAttention(
                 "操作已发送但尚未确认", "operation_uncertain")) as fill:
            with self.assertRaises(helper.LoginAttention) as error:
                self.client.fill(current, "password", value)
        self.assertEqual(error.exception.code, "operation_uncertain")
        self.assertNotIn(value, str(error.exception))
        fill.assert_called_once()

    def test_read_only_unicode_never_pushes_or_writes(self):
        self.client.read_only_mode = True
        current = helper.Snapshot(SPORTS, form(username="123456789", focused="password"), "form")
        with mock.patch.object(helper.unicode_input, "fill") as fill, \
             mock.patch.object(self.client, "_call") as call:
            with self.assertRaises(helper.LoginAttention):
                self.client.fill(current, "password", "Synthetic！")
        call.assert_not_called(); fill.assert_not_called()

    def test_nonpassword_unicode_target_is_never_written(self):
        current = helper.Snapshot(SPORTS, form(username="123456789", focused="password"), "form")
        helper._unique(current.root, "password").set("password", "false")
        with mock.patch.object(helper.unicode_input, "fill") as fill:
            with self.assertRaises(helper.LoginAttention):
                self.client.fill(current, "password", "Synthetic！")
        fill.assert_not_called()

    def test_cancellation_does_not_start_subprocess(self):
        self.client.cancelled = lambda: True
        with mock.patch.object(subprocess, "run") as run:
            with self.assertRaises(helper.LoginAttention):
                self.client._call("shell", "anything")
        run.assert_not_called()

    def test_wrong_avd_does_not_read_or_touch_ui(self):
        with mock.patch.object(self.client, "_call", return_value=b"OtherAVD\n") as call:
            with self.assertRaises(helper.LoginAttention):
                self.client.snapshot()
        self.assertEqual(call.call_count, 1)

    def test_unknown_version_does_not_read_or_touch_ui(self):
        with mock.patch.object(self.client, "_call", side_effect=[b"Test_Private_AVD\n", b"versionCode=999 versionName=9.0"]) as call:
            with self.assertRaises(helper.LoginAttention):
                self.client.snapshot()
        self.assertEqual(call.call_count, 2)

    def test_snapshot_uses_memory_tty_and_no_ui_file(self):
        raw = b"UI dump:\r\n" + ET.tostring(form()) + b"\r\nUI hierarchy dumped to: /dev/tty\r\n"
        with mock.patch.object(self.client, "_identity"), mock.patch.object(self.client, "_activity", return_value=SPORTS), mock.patch.object(self.client, "_call", return_value=raw) as call:
            self.assertEqual(self.client.snapshot().state, "form")
        self.assertEqual(call.call_args.args, ("shell", "-tt", "uiautomator", "dump", "/dev/tty"))
        self.assertEqual(list(self.base.glob("*.xml")), [])

    @staticmethod
    def stack(package, activity, background=""):
        return ("mResumedActivity: ActivityRecord{123 u0 " + package + "/" + activity + " t5}\n" + background).encode()

    def test_launcher_launches_official_entry_once_without_force_stop(self):
        launcher = self.stack("com.android.launcher", ".Launcher")
        login = self.stack(P, ".ui.login.OneKeyLoginActivity")
        with mock.patch.object(self.client, "_identity"), mock.patch.object(self.client, "_call", side_effect=[launcher, launcher, b"Status: ok", login]) as call:
            self.client.prepare_foreground()
        self.assertEqual(call.call_args_list[2].args,
                         ("shell", "am", "start", "-W", "-n", P + "/.ui.splash.StartPageActivity"))
        self.assertEqual(sum("am" in item.args for item in call.call_args_list), 1)
        self.assertNotIn("force-stop", repr(call.call_args_list))

    def test_background_run_blocks_launcher_start(self):
        for activity in (".ui.run.RunOutsideActivity", ".ui.run.CollegeRunMoveActivity"):
            text = self.stack("com.android.launcher", ".Launcher",
                              "* Hist #1: ActivityRecord{a4 u0 " + P + "/" + activity + " t4}\n")
            with mock.patch.object(self.client, "_identity"), mock.patch.object(self.client, "_call", return_value=text) as call:
                with self.assertRaises(helper.LoginAttention):
                    self.client.prepare_foreground()
            self.assertEqual(call.call_count, 1)
            self.assertNotIn("am", call.call_args.args)

    def test_front_run_blocks_any_navigation(self):
        text = self.stack(P, ".ui.run.RunOutsideActivity")
        with mock.patch.object(self.client, "_identity"), mock.patch.object(self.client, "_call", return_value=text) as call:
            with self.assertRaises(helper.LoginAttention):
                self.client.prepare_foreground()
        self.assertEqual(call.call_count, 1)
        self.assertNotIn("am", call.call_args.args)

    def test_background_run_blocks_navigation_even_if_home_is_foreground(self):
        text = self.stack(P, ".ui.home.HomeActivity",
                          "* Hist #1: ActivityRecord{a4 u0 " + P + "/.ui.run.RunOutsideActivity t4}\n")
        with mock.patch.object(self.client, "_identity"), mock.patch.object(self.client, "_call", return_value=text) as call:
            with self.assertRaises(helper.LoginAttention):
                self.client.prepare_foreground()
        self.assertEqual(call.call_count, 1)

    def test_expired_run_reference_does_not_block_current_home(self):
        text = home_stack_with_old_run().encode()
        with mock.patch.object(self.client, "_identity"), mock.patch.object(self.client, "_call", return_value=text) as call:
            self.client.prepare_foreground()
        self.assertEqual(call.call_count, 1)
        self.assertNotIn("am", call.call_args.args)

    def test_target_is_not_restarted_or_misclassified_as_a_live_run(self):
        text = self.stack(P, ".ui.run.RunOutsideTargetActivity")
        with mock.patch.object(self.client, "_identity"), mock.patch.object(self.client, "_call", return_value=text) as call:
            self.client.prepare_foreground()
        self.assertEqual(call.call_count, 1)

    def test_guard_refuses_background_run_that_appeared_before_tap(self):
        current = helper.Snapshot(helper.HOME_ACTIVITY, home(), "home")
        text = self.stack(P, ".ui.home.HomeActivity",
                          "* Hist #1: ActivityRecord{a4 u0 " + P + "/.ui.run.RunOutsideActivity t4}\n")
        with mock.patch.object(self.client, "_identity"), mock.patch.object(self.client, "_call", return_value=text) as call:
            with self.assertRaises(helper.LoginAttention):
                self.client.tap(current, "navigation_me")
        self.assertEqual(call.call_count, 1)

    def test_guard_allows_current_home_despite_detached_last_paused_run(self):
        current = helper.Snapshot(helper.HOME_ACTIVITY, home(), "home")
        text = home_stack_with_old_run().encode()
        with mock.patch.object(self.client, "_identity"), mock.patch.object(self.client, "_read_layout", return_value=home()), mock.patch.object(self.client, "_activity", return_value=helper.HOME_ACTIVITY), mock.patch.object(self.client, "_call", side_effect=[text, b""]) as call:
            self.client.tap(current, "navigation_me")
        self.assertEqual(call.call_count, 2)
        self.assertEqual(call.call_args.args, ("shell", "input", "tap", "60", "40"))

    def test_swipe_requires_observed_screen_size_before_any_gesture(self):
        current = helper.Snapshot(helper.HOME_ACTIVITY, home(), "home")
        with mock.patch.object(self.client, "_guard"), mock.patch.object(self.client, "_call", return_value=b"Physical size: 1080x1920\n") as call:
            with self.assertRaises(helper.LoginAttention):
                self.client.swipe(current, "down")
        self.assertEqual(call.call_args.args, ("shell", "wm", "size"))

    def test_swipe_uses_only_observed_bounded_coordinates(self):
        current = helper.Snapshot(helper.HOME_ACTIVITY, home(), "home")
        for direction, coordinates in (("top", ("400", "1030")), ("down", ("1030", "380"))):
            with mock.patch.object(self.client, "_guard"), mock.patch.object(self.client, "_call", side_effect=[b"Physical size: 720x1280\n", b""]) as call:
                self.client.swipe(current, direction)
            self.assertEqual(call.call_args.args,
                             ("shell", "input", "swipe", "360", coordinates[0], "360", coordinates[1], "500"))

    def test_existing_unknown_app_page_is_not_restarted(self):
        text = self.stack(P, ".ui.UnknownActivity")
        with mock.patch.object(self.client, "_identity"), mock.patch.object(self.client, "_call", return_value=text) as call:
            self.client.prepare_foreground()
        self.assertEqual(call.call_count, 1)
        self.assertNotIn("am", call.call_args.args)

    def test_run_appearing_before_launch_cancels_launch(self):
        launcher = self.stack("com.android.launcher", ".Launcher")
        changed = self.stack("com.android.launcher", ".Launcher",
                             "* Hist #1: ActivityRecord{a4 u0 " + P + "/.ui.run.RunOutsideActivity t4}\n")
        with mock.patch.object(self.client, "_identity"), mock.patch.object(self.client, "_call", side_effect=[launcher, changed]) as call:
            with self.assertRaises(helper.LoginAttention):
                self.client.prepare_foreground()
        self.assertEqual(call.call_count, 2)
        self.assertFalse(any("am" in item.args for item in call.call_args_list))

    def test_stdin_exception_is_generic(self):
        from android_connection import ConnectionError
        with mock.patch("android_connection.execute", side_effect=ConnectionError("operation_uncertain", "操作结果尚未确认。")):
            with self.assertRaises(helper.LoginAttention) as captured:
                self.client._call("shell", "-T", stdin=b"private password")
        self.assertNotIn("private", str(captured.exception))
        self.assertNotIn("secret-argv", str(captured.exception))


if __name__ == "__main__":
    unittest.main()
