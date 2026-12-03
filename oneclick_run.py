"""One explicitly requested run on the already configured, single owned AVD."""
import argparse
from contextlib import contextmanager
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid

import gps_replay
import oneclick_ui as ui
import run_settings
import start_environment as environment
import login_helper
import android_connection
import app_compat
import ui_sampling
import task_pause
import campus_replay_session as replay_session

BASE = Path(__file__).resolve().parent
CACHE = BASE / "setup-cache"
sys.path.insert(0, str(CACHE))
from read_run_ocr import recognize, run_metrics

SERIAL = "emulator-5560"
PACKAGE = "com.gkid.crazyrope"
HOME = PACKAGE + ".ui.home.HomeActivity"
TARGET = PACKAGE + ".ui.run.RunOutsideTargetActivity"
RUN = PACKAGE + ".ui.run.RunOutsideActivity"
LOCK = BASE / "oneclick-run.lock"
STOP = BASE / "stop-oneclick-run.flag"
RESULT = BASE / "oneclick-last-result.json"
VERIFICATION = BASE / "result-verification.json"
SHANGHAI = dt.timezone(dt.timedelta(hours=8))
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NATIVE_OBSERVATION_CODES = frozenset({
    "native_page_unavailable", "native_identity_unavailable", "native_metrics_unavailable",
})
RECOVERABLE_CONNECTION_CODES = frozenset({
    "transport_unavailable", "connection_timeout", "command_timeout", "page_busy",
})


class NeedsAttention(RuntimeError):
    pass


class ObservationAttention(NeedsAttention):
    def __init__(self, code, message, action=""):
        super().__init__(message)
        self.code, self.action = code, action


def local_now():
    return dt.datetime.now(SHANGHAI)


def save_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


class Runner:
    def __init__(self, requested_at=None, target_distance_m=6000):
        self.requested_at = time.time() if requested_at is None else requested_at
        _, self.adb, self.env = environment.load_environment()
        self.folder = CACHE / "oneclick-runs" / local_now().strftime("%Y%m%d-%H%M%S-%f")
        self.folder.mkdir(parents=True, exist_ok=False)
        self.plan = run_settings.build_plan(BASE, target_distance_m=target_distance_m,
                                            output_dir=self.folder / "plan")
        self.controller = None
        self.controller_log = None
        self.started_native = False
        self.result = {"started_at": local_now().isoformat(), "serial": SERIAL,
                       "state": "checking", "platform_submission_verified": False,
                       "run_plan": self.plan}

    def note(self, text):
        try:
            print(text, flush=True)
        except (OSError, ValueError):
            pass
        try:
            with (self.folder / "operation.log").open("a", encoding="utf-8") as stream:
                stream.write(local_now().isoformat(timespec="seconds") + " " + text + "\n")
        except OSError as exc:
            self.result.setdefault("log_warnings", []).append(str(exc))

    def _cancelled(self):
        return (not getattr(self, "read_only_recovery", False)
                and not getattr(self, "pause_observation", False) and STOP.exists())

    @contextmanager
    def _pause_observation(self):
        """Allow only bounded observations while the pause marker remains set."""
        previous = getattr(self, "pause_observation", False)
        self.pause_observation = True
        try:
            yield
        finally:
            self.pause_observation = previous

    def _native_session_stamp(self):
        text = self.adb_call("shell", "dumpsys", "activity", "activities").decode("utf-8", "replace")
        stamps = set()
        for line in text.splitlines():
            if "mResumedActivity:" not in line and "topResumedActivity=" not in line:
                continue
            match = re.search(r"ActivityRecord\{([0-9a-fA-F]+)\s+.*?com\.gkid\.crazyrope/"
                              r"(?:\.ui\.run\.RunOutsideActivity|com\.gkid\.crazyrope\.ui\.run\.RunOutsideActivity)"
                              r"\s+t([0-9]+)", line)
            if match:
                stamps.add((match[1].lower(), match[2]))
        if len(stamps) != 1:
            raise ObservationAttention("native_identity_unavailable",
                                       "尚不能核对原生运动会话，已保持暂停；请查看对应模拟器。")
        return next(iter(stamps))

    def _continuation_sample(self):
        """Require the same live native record; never click Continue or Start."""
        with self._pause_observation():
            if self.activity() != RUN:
                raise ObservationAttention("native_page_unavailable",
                                           "原运动页面未在前台，请先打开原记录；不能把新记录当作续跑。")
            stamp = self._native_session_stamp()
            original_stamp = getattr(self, "native_session_stamp", None)
            if original_stamp is not None and stamp != original_stamp:
                raise NeedsAttention("原运动会话已变化，不能接续；未重新开始或覆盖记录。")
            observation = self.ocr("pause-observation", "zh-Hans-CN")
            compact = "".join(observation.get("text", "").split())
            if ui.classify_finish_screen(observation) != "unknown":
                raise NeedsAttention("原运动页面已进入结束流程，不能当作原任务继续；请本人查看对应记录。")
            if ("户外跑进行中" not in compact
                    or any(word in compact for word in ("已暂停", "暂停中", "继续跑步", "继续运动"))):
                raise ObservationAttention("native_page_unavailable",
                                           "请在应用中恢复原跑步页面后再点继续任务；本工具没有点击开始、结束或保存。")
            metrics = run_metrics(self.recognize_image(self.folder / "pause-observation.png", "en-US"))
            value, elapsed = metrics.get("distance_km"), metrics.get("elapsed")
            if (type(value) not in (int, float) or not math.isfinite(value)
                    or not 0 <= value < self.plan["target_distance_m"] / 1000
                    or not isinstance(elapsed, str) or re.fullmatch(r"[0-9]{1,3}:[0-5][0-9]", elapsed) is None):
                raise ObservationAttention("native_metrics_unavailable",
                                           "原记录里程或计时尚不能核对，已保持暂停；未从路线起点重放。")
            if self.activity() != RUN:
                raise ObservationAttention("native_page_unavailable", "读取期间原运动页面暂不可见，已保持暂停。")
            if self._native_session_stamp() != stamp:
                raise NeedsAttention("读取期间原运动会话发生变化，已保持暂停。")
            minutes, seconds = elapsed.split(":")
            return {"stamp": stamp, "distance_km": value, "elapsed_seconds": int(minutes) * 60 + int(seconds)}

    def _last_native_sample(self, last_distance):
        """Retain this live owner's evidence; initial zero is only a comparison bound."""
        stamp = getattr(self, "native_session_stamp", None)
        elapsed = getattr(self, "last_native_elapsed", 0)
        if (not isinstance(stamp, tuple) or len(stamp) != 2
                or not all(isinstance(value, str) and value for value in stamp)
                or type(last_distance) not in (int, float) or not math.isfinite(last_distance)
                or not 0 <= last_distance < self.plan["target_distance_m"] / 1000
                or type(elapsed) is not int or elapsed < 0):
            raise NeedsAttention("没有可核对的原运动会话采样，不能建立续跑等待；请本人处理原记录。")
        return {"stamp": stamp, "distance_km": last_distance, "elapsed_seconds": elapsed}

    def _pause_for_observation(self, last_distance, reason):
        """Stop movement and keep the owner alive; never recover authentication."""
        self._last_native_sample(last_distance)
        for path in (STOP, BASE / "stop-campus-replay.flag"):
            try:
                with path.open("xb") as stream:
                    stream.write(b"Waiting for explicit continuation after unavailable native observation.\n")
            except FileExistsError:
                pass
        self.result["pause_reason"] = str(reason)
        self.note("原运动页面暂不可核对，正在停止定位并保留原任务：" + str(reason))
        return self.pause_and_wait(last_distance)

    @staticmethod
    def _marker_bytes(path):
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or path.is_symlink()
                or getattr(info, "st_file_attributes", 0) & 0x400 or not 0 < info.st_size <= 8192):
            raise NeedsAttention("暂停标记格式不明，未恢复轨迹。")
        raw = path.read_bytes()
        after = path.lstat()
        if (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size) != (
                after.st_dev, after.st_ino, after.st_mtime_ns, after.st_size):
            raise NeedsAttention("暂停标记正在变化，请重新检查。")
        return raw

    def _archive_pause_marker(self, path, expected, prefix):
        destination = self.folder / (prefix + uuid.uuid4().hex + ".flag")
        path.rename(destination)
        if self._marker_bytes(destination) != expected:
            if not path.exists():
                destination.rename(path)
            raise NeedsAttention("恢复时收到新的停止请求，未启动轨迹；请求标记保留。")
        return destination

    def pause_and_wait(self, last_distance, *, interrupted=False):
        """Keep this exact runner/plan/native session alive until explicit resume."""
        paused_at = time.monotonic()
        route = gps_replay.load_route(self.plan["route_path"])
        cached_baseline = interrupted
        if interrupted:
            stopped_state = replay_session.inspect_interrupted_checkpoint(self.plan, route, require_zero=False)
            sample = self._last_native_sample(last_distance)
        else:
            self.note("正在暂停：等待轨迹退出并确认速度归零；原运动记录保留。")
            try:
                self.stop_controller()
            except (NeedsAttention, android_connection.ConnectionError) as exc:
                if (self.controller is None or self.controller.poll() is None
                        or isinstance(exc, android_connection.ConnectionError)
                        and exc.code not in RECOVERABLE_CONNECTION_CODES):
                    raise
                try:
                    stopped_state = replay_session.inspect_interrupted_checkpoint(self.plan, route, require_zero=False)
                    sample = self._last_native_sample(last_distance)
                except (OSError, ValueError, RuntimeError):
                    raise exc
                interrupted = cached_baseline = True
            else:
                stopped_state = replay_session._load_resume_state(self.plan, route)
                try:
                    sample = self._continuation_sample()
                except (ObservationAttention, android_connection.ConnectionError, ui_sampling.SamplingBusy) as exc:
                    if (isinstance(exc, ObservationAttention) and exc.code not in NATIVE_OBSERVATION_CODES
                            or isinstance(exc, android_connection.ConnectionError)
                            and exc.code not in RECOVERABLE_CONNECTION_CODES):
                        raise
                    sample = self._last_native_sample(last_distance)
                    cached_baseline = True
        original_stamp = getattr(self, "native_session_stamp", sample["stamp"])
        if sample["stamp"] != original_stamp:
            raise NeedsAttention("原运动会话已变化，不能接续；未重新开始或覆盖记录。")
        if sample["distance_km"] + .005 < last_distance:
            raise NeedsAttention("当前里程小于刚才采样，不能确认是同一条运动记录；未恢复轨迹。")
        stop_bytes = self._marker_bytes(STOP)
        stop_stamp = (STOP.stat().st_ino, STOP.stat().st_mtime_ns, STOP.stat().st_size)
        replay_stop = BASE / "stop-campus-replay.flag"
        replay_stop_bytes = self._marker_bytes(replay_stop)
        ticket = task_pause.publish(BASE, SERIAL, self.plan["plan_path"], self.plan["target_distance_m"])
        distance_observed = not cached_baseline or getattr(self, "last_native_distance_observed", False) is True
        self.result.update(state="paused", pause_started_at=local_now().isoformat(),
                           pause_application_distance_km=sample["distance_km"] if distance_observed else None,
                           pause_baseline_source=("original_session_only" if not distance_observed
                                                  else "last_verified_sample" if cached_baseline else "current_page"),
                           pause_replay_elapsed_seconds=stopped_state["elapsed_seconds"])
        save_json(self.folder / "result.json", self.result)
        save_json(RESULT, self.result)
        self.note("任务已暂停：定位移动意外中断，原轨迹位置和任务已保留；连接恢复后点“继续任务”核对并接续。"
                  if interrupted else "任务已暂停：轨迹已归零，原里程保留；请先处理登录或页面提示、恢复原运动页面，再点“继续任务”。"
                  if cached_baseline else "任务已暂停：轨迹已归零，原里程保留；应用可能继续计时，请点“继续任务”接续。")
        try:
            while True:
                elapsed = stopped_state["elapsed_seconds"]
                remaining = max(0, self.plan["replay_timeout_seconds"] - elapsed)
                now = local_now()
                if (time.monotonic() - paused_at > 1800 or now.hour < 6
                        or now + dt.timedelta(seconds=remaining) >= now.replace(hour=22, minute=0, second=0, microsecond=0)):
                    raise NeedsAttention("暂停等待已到时间上限，请本人处理原记录；未自动新建或提交运动。")
                if (self._marker_bytes(STOP) != stop_bytes
                        or (STOP.stat().st_ino, STOP.stat().st_mtime_ns, STOP.stat().st_size) != stop_stamp):
                    raise NeedsAttention("收到新的停止请求，已结束续跑等待；原记录请在应用内处理。")
                if not task_pause.is_requested(BASE, ticket):
                    time.sleep(.5)
                    continue
                try:
                    current = self._continuation_sample()
                    growth_limit = .35 if interrupted or cached_baseline else .03
                    if (current["stamp"] != sample["stamp"]
                            or current["distance_km"] + .005 < sample["distance_km"]
                            or abs(current["distance_km"] - sample["distance_km"]) > growth_limit
                            or current["elapsed_seconds"] + 2 < sample["elapsed_seconds"]):
                        raise NeedsAttention("原记录、里程或计时已变化，不能安全接续；请本人查看原记录。")
                    with self._pause_observation():
                        self.check_package()
                    if interrupted:
                        checkpoint = replay_session.inspect_interrupted_checkpoint(self.plan, route, require_zero=False)
                        if checkpoint["elapsed_seconds"] != stopped_state["elapsed_seconds"]:
                            raise NeedsAttention("中断检查点发生变化，未恢复轨迹。")
                        if checkpoint.get("gps_zero_speed_command_succeeded") is not True:
                            point = gps_replay.interpolate(route, checkpoint["elapsed_seconds"])
                            command = gps_replay.geo_command(str(self.adb), SERIAL, point,
                                                             speed_mps=0.0, satellites=8)
                            stopped_state = replay_session.prepare_interrupted_resume(
                                self.plan, route, zero_speed_action=lambda: gps_replay.run_adb(command))
                        else:
                            stopped_state = replay_session.prepare_interrupted_resume(self.plan, route)
                        self.result["gps_zero_speed_command_succeeded"] = True
                        interrupted = False
                        sample = current
                    replay_session._load_resume_state(self.plan, route)
                except (NeedsAttention, android_connection.ConnectionError, ui_sampling.SamplingBusy,
                        OSError, ValueError, RuntimeError) as exc:
                    task_pause.clear_request(BASE, ticket)
                    self.note("任务已暂停：继续检查未通过；" + str(exc) + " 处理后请再点“继续任务”。")
                    continue
                if (self._marker_bytes(STOP) != stop_bytes or self._marker_bytes(replay_stop) != replay_stop_bytes
                        or (STOP.stat().st_ino, STOP.stat().st_mtime_ns, STOP.stat().st_size) != stop_stamp):
                    raise NeedsAttention("暂停期间收到了新请求或标记变化，未恢复轨迹。")
                task_pause.mark_resuming(BASE, ticket)
                archived_stop = self._archive_pause_marker(STOP, stop_bytes, "pause-stop-")
                archived_stamp = (archived_stop.stat().st_ino, archived_stop.stat().st_mtime_ns, archived_stop.stat().st_size)
                if archived_stamp != stop_stamp:
                    if not STOP.exists():
                        archived_stop.rename(STOP)
                    raise NeedsAttention("恢复时收到新的停止请求，未启动轨迹。")
                self._archive_pause_marker(replay_stop, replay_stop_bytes, "pause-replay-stop-")
                if STOP.exists() or replay_stop.exists():
                    raise NeedsAttention("恢复前收到新的停止请求，未启动轨迹。")
                log = self.folder / ("controller-resume-" + uuid.uuid4().hex + ".log")
                if self.controller_log:
                    self.controller_log.close()
                self.controller_log = log.open("wb")
                self.controller = subprocess.Popen(
                    [sys.executable, "-u", str(BASE / "campus_replay_session.py"), "--resume-session",
                     "--plan", self.plan["plan_path"]], cwd=BASE, env=self.env,
                    stdout=self.controller_log, stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
                self.result.update(state="running", resumed_at=local_now().isoformat(),
                                   gps_zero_speed_command_succeeded=False)
                self.result.setdefault("resumptions", []).append({"application_distance_km": current["distance_km"],
                                                                  "replay_elapsed_seconds": elapsed})
                self.note("任务已继续：接续原位置和原目标，里程由应用继续累计；未点击新的开始。")
                return time.monotonic() - paused_at
        finally:
            try:
                task_pause.clear_request(BASE, ticket)
            finally:
                task_pause.close(BASE, ticket)

    def recover_route_interruption(self, last_distance):
        """Keep a live owner waiting for explicit recovery of its original route."""
        if self.controller is None or self.controller.poll() is None:
            raise NeedsAttention("原定位控制器尚未确认退出，不能重复恢复轨迹。")
        stamp = getattr(self, "native_session_stamp", None)
        if (not isinstance(stamp, tuple) or len(stamp) != 2
                or not all(isinstance(value, str) and value for value in stamp)):
            raise NeedsAttention("没有启动时的原运动会话证明，不能自动接续这条旧记录。")
        replay_session.inspect_interrupted_checkpoint(self.plan, gps_replay.load_route(self.plan["route_path"]),
                                                       require_zero=False)
        for path in (STOP, BASE / "stop-campus-replay.flag"):
            try:
                with path.open("xb") as stream:
                    stream.write(b"Waiting for explicit continuation after a route interruption.\n")
            except FileExistsError:
                pass
        return self.pause_and_wait(last_distance, interrupted=True)

    def _needs_interruption_recovery(self, return_code):
        if return_code is None:
            return False
        if return_code != 0:
            return True
        path = BASE / "campus-replay-state.json"
        try:
            if path.is_symlink() or path.stat().st_size > 65536:
                return False
            state = json.loads(path.read_text(encoding="utf-8"))
            return (state.get("serial") == SERIAL and state.get("plan_path") == self.plan["plan_path"]
                    and state.get("state") in {"stopped", "failed", "interrupted"})
        except (OSError, ValueError, AttributeError):
            return False

    def adb_call(self, *args, timeout=15, total_timeout=None):
        # Mutating commands are issued once. Only observations can be retried by
        # the shared transport; losing a reply must never repeat Start/Finish.
        read_only = not (args[:2] in (("shell", "input"), ("shell", "am")))
        return android_connection.execute(
            self.adb, SERIAL, args, env=self.env, expected_avd=environment.AVD_NAME,
            timeout=timeout, total_timeout=total_timeout if total_timeout is not None else timeout + (12 if read_only else 0),
            read_only=read_only, cancelled=self._cancelled,
            on_status=lambda item: self.note(item.get("message", "正在核对连接。")),
        )

    def activity(self):
        text = self.adb_call("shell", "dumpsys", "activity", "activities").decode("utf-8", "replace")
        for line in text.splitlines():
            if "mResumedActivity:" in line or "topResumedActivity=" in line:
                match = re.search(r"com\.gkid\.crazyrope/([\w.$]+)", line)
                if match:
                    value = match[1]
                    return PACKAGE + value if value.startswith(".") else value
        return None

    def tap(self, x, y):
        if STOP.exists():
            raise NeedsAttention("收到停止请求。")
        self.adb_call("shell", "input", "tap", str(round(x)), str(round(y)))

    def xml(self):
        # /dev/tty returns a fresh in-memory document. Never cat an old dump if
        # UIAutomator timed out; no account XML is written to shared logs.
        deadline = time.monotonic() + 32
        for attempt in range(2):
            try:
                remaining = deadline - time.monotonic()
                if remaining <= .2:
                    raise ui_sampling.SamplingBusy("页面读取已到等待上限。")
                with ui_sampling.sample(BASE, SERIAL, timeout=min(8, remaining), cancelled=self._cancelled):
                    remaining = deadline - time.monotonic()
                    if remaining <= .2:
                        raise ui_sampling.SamplingBusy("页面读取已到等待上限。")
                    data = self.adb_call("shell", "-tt", "uiautomator", "dump", "/dev/tty",
                                         timeout=min(12, remaining), total_timeout=min(18, remaining))
                    start = data.find(b"<?xml")
                    if start < 0:
                        start = data.find(b"<hierarchy")
                    end = data.find(b"</hierarchy>", max(0, start))
                    if start < 0 or end < 0:
                        raise ValueError("界面读取尚未返回完整内容。")
                    return ui.parse_xml(data[start:end + len(b"</hierarchy>")])
            except (ValueError, ui_sampling.SamplingBusy, android_connection.ConnectionError) as exc:
                if isinstance(exc, android_connection.ConnectionError) and exc.code not in {
                        "command_timeout", "page_busy", "transport_unavailable", "offline", "not_connected"}:
                    raise
                if attempt:
                    if isinstance(exc, android_connection.ConnectionError):
                        raise
                    raise NeedsAttention("页面繁忙，尚未读到完整界面；请待页面稳定后重试。") from exc
                self.note("页面暂未读完，正在重新采样；不会重复点击。")
                time.sleep(.6)

    def tap_node(self, root, *, resource_id=None, text=None):
        self.tap(*ui.find_node_center(root, resource_id=resource_id, text=text))

    def screenshot(self, label="latest"):
        path = self.folder / (label + ".png")
        deadline = time.monotonic() + 32
        for attempt in range(2):
            remaining = deadline - time.monotonic()
            if remaining <= .2:
                raise NeedsAttention("截图读取已到等待上限，请待画面稳定后重试。")
            with ui_sampling.sample(BASE, SERIAL, timeout=min(8, remaining), cancelled=self._cancelled):
                remaining = deadline - time.monotonic()
                if remaining <= .2:
                    raise NeedsAttention("截图读取已到等待上限，请待画面稳定后重试。")
                data = self.adb_call("exec-out", "screencap", "-p",
                                     timeout=min(12, remaining), total_timeout=min(18, remaining))
            if (data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 45
                    and data[-12:-8] == b"\x00\x00\x00\x00" and data[-8:-4] == b"IEND"):
                temporary = path.with_suffix(".png.tmp")
                temporary.write_bytes(data)
                temporary.replace(path)
                return path
            if not attempt:
                self.note("截图尚未完整返回，正在重新读取。")
                time.sleep(.4)
        raise NeedsAttention("截图为空或不完整，请待画面稳定后重试；未据此判定模拟器断连。")

    def recognize_image(self, path, language):
        with ui_sampling.ocr_slot(timeout=12, cancelled=self._cancelled):
            try:
                return recognize(path, language)
            except subprocess.TimeoutExpired as exc:
                raise NeedsAttention("画面识别超时，请待页面稳定后重新核验。") from exc

    def ocr(self, label="latest", language="en-US"):
        path = self.screenshot(label)
        result = self.recognize_image(path, language)
        if result["width"] != 720 or result["height"] != 1280:
            raise NeedsAttention("当前画面尺寸与已验证配置不同，请恢复原模拟器显示设置。")
        return result

    def check_package(self):
        version = app_compat.inspect_package_version(self.adb_call)
        self.result["app_version"] = version.as_dict()
        app_compat.require_verified(version)
        date = self.adb_call("shell", "date", "+%Y-%m-%dT%z").decode().strip()
        if date != local_now().strftime("%Y-%m-%dT+0800"):
            raise NeedsAttention("模拟器日期或时区不匹配，请先校正为上海时间。")

    def campus(self, navigate):
        current = self.activity()
        if current == RUN or (current and "CollegeRunMoveActivity" in current):
            raise NeedsAttention("应用中已有跑步进行中，请先处理该次记录。")
        if not navigate and current != HOME:
            raise NeedsAttention("请先在模拟器中打开校园的阳光跑主页，再检查。")
        if navigate and current == TARGET:
            self.adb_call("shell", "input", "keyevent", "KEYCODE_BACK")
            time.sleep(1)
        elif navigate and current != HOME:
            self.adb_call("shell", "am", "start", "-n", PACKAGE + "/.ui.splash.StartPageActivity")
            time.sleep(5)
        root = (login_helper.prepare_campus_notices(BASE, SERIAL, environment.AVD_NAME,
                                                    cancelled=self._cancelled)
                if navigate else self.xml())
        try:
            return ui.campus_progress(root), root
        except ValueError:
            if not navigate:
                return self._wait_campus(root)
        self.tap_node(root, resource_id=PACKAGE + ":id/navigation_school")
        time.sleep(5)
        return self._wait_campus()

    def _wait_campus(self, root=None):
        """Allow a loaded page to settle without navigation or repeated taps."""
        for attempt in range(3):
            if root is None:
                root = self.xml()
            try:
                return ui.campus_progress(root), root
            except ValueError:
                root = None
                if attempt < 2:
                    self.note("校园进度尚未显示完整，正在等页面更新。")
                    time.sleep(1.5)
        raise NeedsAttention("尚未读到校园阳光跑进度，请打开对应校园主页后点‘重新核验结果’；无需重新开始。")

    def preflight(self, navigate):
        if (BASE / "campus-replay.lock").exists():
            raise NeedsAttention("已有校园回放或未处理的会话锁，请先处理现有会话。")
        self.check_package()
        progress, root = self.campus(navigate)
        self.result["before"] = progress
        self.screenshot("before")
        if progress["daily_limit_km"] != 6 or not 0 <= progress["today_km"] <= 6:
            raise NeedsAttention("每日上限或今日进度与已验证配置不同，请先检查学校要求。")
        target_km = self.plan["target_distance_m"] / 1000
        if progress["today_km"] + target_km > progress["daily_limit_km"] + 1e-8:
            remaining = max(0, progress["daily_limit_km"] - progress["today_km"])
            self.result["daily_credit_notice"] = {"remaining_km": remaining,
                                                   "target_km": target_km, "blocks_start": False}
            self.note(f"提示：今日剩余可计分里程约{remaining:g}公里；本次仍按{target_km:g}公里继续，实际计分以应用结果为准。")
        now = local_now()
        cutoff = now.replace(hour=22, minute=0, second=0, microsecond=0)
        budget = self.plan["replay_timeout_seconds"]
        if now.hour < 6 or now + dt.timedelta(seconds=budget) >= cutoff:
            minutes = (int(budget) + 59) // 60
            raise NeedsAttention(f"请在06:00之后、且距22:00至少{minutes}分钟时开始。")
        return True, root

    def other_replay_running(self):
        # Read only the process IDs of this tool's replay, without logging command lines.
        script = "$ErrorActionPreference='Stop'; Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*gps_replay.py*' -and $_.CommandLine -like '*--play*' -and $_.CommandLine -like '*emulator-5560*' -and $_.Name -match '^python' } | Select-Object -ExpandProperty ProcessId"
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                                capture_output=True, text=True, timeout=15, creationflags=NO_WINDOW)
        if result.returncode:
            raise NeedsAttention("未能确认是否已有回放，请关闭手动回放后重试。")
        return bool(result.stdout.strip())

    def prepare(self):
        if self.other_replay_running():
            raise NeedsAttention("手动GPS回放仍在运行，请先停止它。")
        self.result["stage"] = "gnss_check"
        self.note("正在检查定位连接与兼容状态，检查完成后才会选择目标。")
        gnss = environment.ensure_local_gnss(self.env, SERIAL)
        if isinstance(gnss, dict):
            self.result["gnss"] = {key: gnss.get(key) for key in
                                   ("ok", "code", "action", "phase", "adbd_restored")}
        self.result["stage"] = "gps_initial_position"
        archive = self.folder / "previous-session"
        archive.mkdir()
        for relative in ("campus-replay-state.json", "setup-cache/campus-replay.log"):
            path = BASE / relative
            if path.exists():
                shutil.copy2(path, archive / path.name)
        for marker in (BASE / "stop-campus-replay.flag",):
            if marker.exists():
                marker.rename(archive / marker.name)
        self.plan = run_settings.load_plan(BASE, self.plan["plan_path"])
        route = gps_replay.load_route(self.plan["route_path"])
        gps_replay.run_adb(gps_replay.geo_command(str(self.adb), SERIAL, route[0], speed_mps=0.0, satellites=8))

    def _goal_selection(self, label):
        if self.activity() != TARGET:
            raise NeedsAttention("没有进入预期的设定目标页面。")
        start = ui.goal_picker_start(self.xml())
        goal = ui.selected_goal_m(self.ocr(label))
        if self.activity() != TARGET:
            raise NeedsAttention("目标选择页面已变化，已停止自动点击。")
        if goal not in ui.GOAL_WHEEL_VALUES_M:
            raise NeedsAttention("目标滚轮当前值未知，请本人选回500米或2至6公里后重试。")
        return goal, start

    def set_goal(self, root):
        self.tap_node(root, resource_id=PACKAGE + ":id/ll_target")
        time.sleep(1)
        target = self.plan["target_distance_m"]
        current, start = self._goal_selection("goal-before")
        # The observed wheel contains 500, 1000, then whole kilometers. Never
        # infer a multi-row jump: OCR must confirm every adjacent selection.
        for index in range(len(ui.GOAL_WHEEL_VALUES_M)):
            if current == target:
                return start
            x, y, expected = ui.goal_picker_step(current, target)
            if self.activity() != TARGET:
                raise NeedsAttention("目标选择页面已变化，已停止自动点击。")
            self.tap(x, y)
            time.sleep(.9)
            current, start = self._goal_selection(f"goal-select-{index + 1}")
            if current != expected:
                raise NeedsAttention("滚轮未停在预期的相邻目标，已停止自动点击，请本人返回校园页后重试。")
        raise NeedsAttention("目标选择步数超过已核验范围，已停止自动点击。")

    def launch(self, start_point):
        # Goal selection and GPS preparation finish before the native timer starts.
        goal, confirmed_start = self._goal_selection("goal-verified")
        if goal != self.plan["target_distance_m"] or confirmed_start != start_point:
            raise NeedsAttention("开始前目标或按钮位置已变化，请本人检查目标设置页。")
        seconds = int(self.plan["target_duration_seconds"])
        self.note(f"目标{self.plan['target_distance_m']}米已确认，配速{run_settings.format_pace(self.plan['pace_seconds_per_km'])}/公里，预计约{seconds // 60}分{seconds % 60:02d}秒。")
        # If the transport loses this reply, observe once; never replay Start.
        self.started_native = True
        try:
            self.tap(*start_point)
        except android_connection.ConnectionError:
            time.sleep(2)
            if self.activity() != RUN:
                raise NeedsAttention("开始操作未收到确认，已停止重发；请检查当前是否已有跑步。") from None
        time.sleep(3.2)
        if self.activity() != RUN:
            raise NeedsAttention("尚未确认原生跑步页面，未启动轨迹；请检查应用当前状态。")
        self.native_session_stamp = self._native_session_stamp()
        self.result["native_started_at"] = local_now().isoformat()
        self.controller_log = (self.folder / "controller.log").open("wb")
        self.controller = subprocess.Popen(
            [sys.executable, "-u", str(BASE / "campus_replay_session.py"), "--new-session",
             "--plan", self.plan["plan_path"]],
            cwd=BASE, env=self.env, stdout=self.controller_log, stderr=subprocess.STDOUT,
            creationflags=NO_WINDOW,
        )
        self.result["state"] = "running"

    def monitor(self):
        target_km = self.plan["target_distance_m"] / 1000
        started = time.monotonic()
        last_distance = 0.0
        last_growth = started
        last_read = started
        last_health = started
        # Avoid six Windows OCR processes all starting on the same second.
        time.sleep((int(SERIAL.rsplit("-", 1)[1]) // 2 % 3) * .65)
        while True:
            if STOP.exists():
                paused_seconds = self.pause_and_wait(last_distance)
                started += paused_seconds
                last_growth = last_read = last_health = time.monotonic()
                continue
            if self._needs_interruption_recovery(self.controller.poll()):
                paused_seconds = self.recover_route_interruption(last_distance)
                started += paused_seconds
                last_growth = last_read = last_health = time.monotonic()
                continue
            try:
                if self.activity() != RUN:
                    raise ObservationAttention("native_page_unavailable",
                                               "原跑步页面已离开前台；请处理登录或页面提示后恢复原记录。")
                metrics = run_metrics(self.ocr())
                original_stamp = getattr(self, "native_session_stamp", None)
                if original_stamp is not None and self._native_session_stamp() != original_stamp:
                    raise NeedsAttention("原运动记录发生变化，已停止自动定位；不会将新记录当作续跑。")
                elapsed_text = metrics.get("elapsed")
                if isinstance(elapsed_text, str) and re.fullmatch(r"[0-9]{1,3}:[0-5][0-9]", elapsed_text):
                    minutes, seconds = elapsed_text.split(":")
                    self.last_native_elapsed = int(minutes) * 60 + int(seconds)
                value = metrics.get("distance_km")
                last_health = time.monotonic()
            except (android_connection.ConnectionError, ui_sampling.SamplingBusy, NeedsAttention) as exc:
                if STOP.exists():
                    continue
                if self._needs_interruption_recovery(self.controller.poll()):
                    paused_seconds = self.recover_route_interruption(last_distance)
                    started += paused_seconds
                    last_growth = last_read = last_health = time.monotonic()
                    continue
                if isinstance(exc, ObservationAttention) and exc.code in NATIVE_OBSERVATION_CODES:
                    paused_seconds = self._pause_for_observation(last_distance, exc)
                    started += paused_seconds
                    last_growth = last_read = last_health = time.monotonic()
                    continue
                if isinstance(exc, NeedsAttention):
                    raise
                if (isinstance(exc, android_connection.ConnectionError)
                        and exc.code not in RECOVERABLE_CONNECTION_CODES):
                    raise
                self.note("正在恢复连接或等待页面采样：" + str(exc))
                if time.monotonic() - last_health > 65:
                    paused_seconds = self._pause_for_observation(last_distance, exc)
                    started += paused_seconds
                    last_growth = last_read = last_health = time.monotonic()
                    continue
                value, metrics = None, {}
            now = time.monotonic()
            if value is not None:
                if type(value) in (int, float) and math.isfinite(value) and value >= 0:
                    self.last_native_distance_observed = True
                last_read = now
                if value > last_distance:
                    last_growth = now
                    last_distance = value
                self.note(f"应用里程 {value:.2f}/{target_km:.2f}公里；实时配速 {metrics.get('pace_min_per_km') or '正在读取'}。")
            else:
                self.note("当前画面未识别到里程，正在等下一次采样；这不表示模拟器断开。")
            if now - last_read > 75:
                paused_seconds = self._pause_for_observation(last_distance, "连续未能读出跑步里程，请查看保留的截图。")
                started += paused_seconds
                last_growth = last_read = last_health = time.monotonic()
                continue
            if now - last_growth > 100 and last_distance < target_km:
                paused_seconds = self._pause_for_observation(last_distance, "应用里程长时间没有增长，请检查原记录和定位。")
                started += paused_seconds
                last_growth = last_read = last_health = time.monotonic()
                continue
            if now - started > self.plan["replay_timeout_seconds"]:
                raise NeedsAttention("本次运行超时，请查看界面。")
            return_code = self.controller.poll()
            if return_code is not None:
                if self._needs_interruption_recovery(return_code):
                    paused_seconds = self.recover_route_interruption(last_distance)
                    started += paused_seconds
                    last_growth = last_read = last_health = time.monotonic()
                    continue
                self.confirm_zero_speed()
                break
            for _ in range(15):
                if STOP.exists() or self.controller.poll() is not None:
                    break
                time.sleep(1)

    def confirm_zero_speed(self):
        state = json.loads((BASE / "campus-replay-state.json").read_text(encoding="utf-8"))
        if state.get("serial") != SERIAL or state.get("plan_path") != self.plan["plan_path"]:
            raise NeedsAttention("回放记录与本次任务不匹配，请检查对应实例。")
        if not state.get("child_process_exited") or not state.get("gps_zero_speed_command_succeeded"):
            raise NeedsAttention("尚未确认回放退出及GPS速度归零，请检查模拟器。")
        self.result["gps_zero_speed_command_succeeded"] = True

    def stop_controller(self):
        if self.controller is None:
            return
        if self.controller.poll() is None:
            (BASE / "stop-campus-replay.flag").write_text("One-click controller requested stop.\n", encoding="utf-8")
            try:
                self.controller.wait(timeout=30)
            except subprocess.TimeoutExpired as exc:
                raise NeedsAttention("停止指令已发出，但回放尚未确认退出；请保留当前会话并检查。") from exc
        self.confirm_zero_speed()

    def finish_native(self):
        target_m = self.plan["target_distance_m"]
        target_km = target_m / 1000
        self.note("回放已完成并归零，正在确认原生结束选项。")
        result = self.ocr("goal-reached", "zh-Hans-CN")
        kind = ui.classify_finish_screen(result)
        if kind != "goal_reached" or ui.goal_reached_distance_m(result) != target_m:
            raise NeedsAttention(f"尚未确认本次{target_km:g}公里达标提示，请在模拟器中查看并结束。")
        try:
            self.tap(583, 704)
        except android_connection.ConnectionError:
            # This is a transition only; observing the resulting options is safe.
            time.sleep(1)
            observed = self.ocr("finish-options-recovery", "zh-Hans-CN")
            if ui.classify_finish_screen(observed) != "finish_options":
                raise NeedsAttention("结束选项操作未收到确认，请本人检查；已停止重复点击。") from None
        time.sleep(1.5)
        options = self.ocr("finish-options", "zh-Hans-CN")
        if (ui.classify_finish_screen(options) != "finish_options"
                or ui.target_option_distance_m(options) != target_m):
            raise NeedsAttention("结束选项与已验证页面不同，已停止自动点击。")
        self.tap(70, 557)
        try:
            self.tap(360, 809)
        except android_connection.ConnectionError:
            self.note("结束确认的响应暂未返回，正在只读检查报告；不会重复结束。")
        for _ in range(5):
            time.sleep(2)
            if ui.classify_finish_screen(self.ocr("summary", "zh-Hans-CN")) == "summary":
                break
        else:
            raise NeedsAttention("尚未读到结束报告，请检查模拟器。")
        metrics = ui.summary_metrics(self.recognize_image(self.folder / "summary.png", "en-US"))
        if (not _same_km(metrics.get("distance_km"), target_km)
                or not metrics.get("elapsed") or not metrics.get("average_pace")):
            raise NeedsAttention("报告数值未能完整确认，请查看汇总截图。")
        self.result["native_summary"] = metrics
        self.result.update(state="report_generated_pending_verification", report_generated_at=local_now().isoformat())
        # Keep the report checkpoint even if a later page read or process fails.
        save_json(self.folder / "result.json", self.result)
        save_json(RESULT, self.result)
        self.note(f"报告：{target_km:.2f}公里，用时{metrics['elapsed']}，平均配速{metrics['average_pace']}。")
        try:
            self.tap(550, 147)
        except android_connection.ConnectionError:
            self.note("报告已生成，正在确认校园页；不会重复关闭或重新开始。")
        time.sleep(3)
        kind = ui.classify_finish_screen(self.ocr("after-summary", "zh-Hans-CN"))
        if kind == "daily_goal":
            try:
                self.tap(632, 144)
            except android_connection.ConnectionError:
                self.note("正在只读确认校园页是否已显示。")
            time.sleep(2)
        progress, _ = self.campus(navigate=False)
        self.screenshot("campus-after")
        self.result["after"] = progress
        before = self.result["before"]
        expected_today = before["today_km"] + target_km
        if progress["daily_limit_km"] != 6 or not _same_km(progress["today_km"], expected_today):
            raise NeedsAttention("训练报告已生成，但校园有效里程尚未确认，请查看校园页。")
        increment = progress["total_km"] - before["total_km"]
        if not _same_km(increment, target_km):
            raise NeedsAttention(f"今日里程已显示，但累计进度尚未确认增加{target_km:g}公里，请查看校园页。")
        self.result.update(state="completed", platform_submission_verified=True,
                           verified_campus_increment_m=round(increment * 1000))
        self.note(f"已完成{target_km:g}公里，校园今日{progress['today_km']:g}/6公里，本次累计增量也已核验。")

    def run(self, check_only):
        try:
            self.result["stage"] = "startup"
            if not check_only:
                if STOP.exists() and STOP.stat().st_mtime < self.requested_at:
                    STOP.rename(self.folder / "previous-stop-oneclick-run.flag")
                if STOP.exists():
                    raise NeedsAttention("收到停止请求。")
                self.result["stage"] = "emulator_startup"
                if environment.main(["--emulator-only"]) != 0:
                    raise NeedsAttention("模拟器未能就绪，请查看启动提示。")
                if STOP.exists():
                    raise NeedsAttention("收到停止请求。")
                self.note("正在检查应用登录状态；需要时使用本机加密保存的运动号登录。")
                self.result["stage"] = "login_check"
                login = login_helper.ensure_login(
                    BASE, SERIAL, environment.AVD_NAME,
                    cancelled=lambda: STOP.exists(),
                )
                self.result["login"] = {"state": login["state"], "message": login["message"]}
                if re.fullmatch(r"[0-9a-f]{64}", str(login.get("account_fingerprint", ""))):
                    self.result["account_fingerprint"] = login["account_fingerprint"]
                if login["state"] not in {"already_logged_in", "logged_in"}:
                    raise NeedsAttention(login["message"])
            self.result["stage"] = "campus_check"
            ready, root = self.preflight(navigate=not check_only)
            if not ready:
                self.result["stage"] = "already_completed"
                return 0
            if check_only:
                self.result.update(state="ready", stage="checked", message="检查通过；本次没有启动跑步。")
                self.note(f"检查通过：可以开始{self.plan['target_distance_m'] / 1000:g}公里；本次只检查，没有启动。")
                return 0
            self.result["stage"] = "gps_preparation"
            self.prepare()
            self.result["stage"] = "goal_selection"
            start_point = self.set_goal(root)
            self.result["stage"] = "native_start"
            self.launch(start_point)
            self.result["stage"] = "monitoring"
            self.monitor()
            self.result["stage"] = "finish_confirmation"
            self.finish_native()
            self.result["stage"] = "completed"
            return 0
        except (Exception, KeyboardInterrupt) as exc:
            self.result["failed_stage"] = self.result.get("stage", "unknown")
            pending = self.result.get("state") == "report_generated_pending_verification"
            self.result.update(state="report_generated_pending_verification" if pending else "needs_attention", platform_submission_verified=False,
                               stage="needs_attention",
                               error=str(exc) or "收到中止请求")
            if isinstance(exc, android_connection.ConnectionError):
                self.result["connection_error"] = {"code": exc.code, "message": str(exc)}
            if isinstance(exc, environment.StartupError):
                self.result["startup_error"] = {"code": exc.code,
                                                "diagnostic_log": exc.diagnostic_log}
            self.note("需要处理：" + self.result["error"])
            try:
                self.stop_controller()
            except Exception as cleanup:
                self.result["cleanup_error"] = str(cleanup)
                self.note(str(cleanup))
            if self.started_native:
                self.result["native_record_retained"] = True
                self.note("原运动记录保留；本次没有自动结束、保存或重建记录。若任务已退出，请在应用内处理原记录。")
            return 1
        finally:
            if self.controller_log:
                self.controller_log.close()
            self.result.update(finished_at=local_now().isoformat(), evidence_folder=str(self.folder))
            save_json(self.folder / "result.json", self.result)
            save_json(RESULT, self.result)


def _same_km(actual, expected):
    """Agree to the UI's hundredth-kilometer precision, without rounding up."""
    return (isinstance(actual, (int, float)) and not isinstance(actual, bool)
            and abs(actual - expected) < .005)


def _owned_evidence_path(value, parent):
    """Reject redirected evidence, including Windows junctions and symlinks."""
    raw, root = Path(value), Path(parent).resolve()
    if not raw.is_absolute():
        raise NeedsAttention("原记录的证据路径无效，不能自动归因。")
    current = raw
    while current != current.parent:
        if current.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(current)):
            raise NeedsAttention("原记录的证据路径经过链接，不能自动归因。")
        if current.resolve() == root:
            break
        current = current.parent
    resolved = raw.resolve()
    if not resolved.is_relative_to(root) or resolved == root:
        raise NeedsAttention("原记录的证据不属于本台实例。")
    return resolved


def _progress_valid(value):
    if not isinstance(value, dict):
        return False
    keys = ("today_km", "daily_limit_km", "total_km", "total_goal_km")
    if any(type(value.get(key)) not in (int, float) or not math.isfinite(value[key]) or value[key] < 0
           for key in keys):
        return False
    return (value["daily_limit_km"] == 6 and value["today_km"] <= 6
            and value["total_km"] <= value["total_goal_km"])


class ResultVerifier(Runner):
    """Read existing evidence and the visible page; never enter the run flow."""

    def __init__(self, lock_token=None, observe_account=False):
        self.read_only_recovery = True
        self.lock_token = lock_token
        self.observe_account = bool(observe_account)
        self.folder = CACHE / "result-verifications" / (local_now().strftime("%Y%m%d-%H%M%S-%f") + "-" + uuid.uuid4().hex[:8])
        self.folder.mkdir(parents=True, exist_ok=False)
        self.result = {"schema_version": 1, "serial": SERIAL,
                       "checked_at": local_now().isoformat(), "state": "pending",
                       "read_only": True, "platform_submission_verified": False,
                       "observation_navigation": False,
                       "observation_navigation_requested": self.observe_account,
                       "original_result_path": str(RESULT), "original_result_sha256": None,
                       "evidence_folder": str(self.folder)}

    def adb_call(self, *args, timeout=15, total_timeout=None):
        # Explicit allowlist makes --verify-result-only non-mutating even if a
        # future helper accidentally calls inherited campus(navigate=True).
        allowed = (args[:3] == ("shell", "dumpsys", "package")
                   or args[:3] == ("shell", "dumpsys", "activity")
                   or args[:2] == ("shell", "date")
                   or args == ("shell", "-tt", "uiautomator", "dump", "/dev/tty")
                   or args == ("exec-out", "screencap", "-p"))
        if not allowed:
            raise NeedsAttention("重新核验仅允许读取当前页面，未发送操作命令。")
        return super().adb_call(*args, timeout=timeout, total_timeout=total_timeout)

    def tap(self, *args):
        raise NeedsAttention("重新核验不会点击、开始或结束记录。")

    def _load_original(self):
        if RESULT.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(RESULT)):
            raise NeedsAttention("原记录文件经过链接，不能自动归因。")
        data = RESULT.read_bytes()
        self.result["original_result_sha256"] = hashlib.sha256(data).hexdigest()
        original = json.loads(data.decode("utf-8"))
        if not isinstance(original, dict) or original.get("serial") != SERIAL:
            raise NeedsAttention("原记录与本台模拟器不匹配。")
        folder = _owned_evidence_path(original.get("evidence_folder", ""), CACHE / "oneclick-runs")
        if folder.parent != (CACHE / "oneclick-runs").resolve():
            raise NeedsAttention("原记录证据目录结构不一致。")
        archived = _owned_evidence_path(str(folder / "result.json"), folder)
        if json.loads(archived.read_text(encoding="utf-8")) != original:
            raise NeedsAttention("原记录与归档证据不一致，不能自动归因。")
        started, finished = (dt.datetime.fromisoformat(original[key]) for key in ("started_at", "finished_at"))
        if (started.utcoffset() != dt.timedelta(hours=8) or finished.utcoffset() != dt.timedelta(hours=8)
                or started.date() != local_now().date() or finished.date() != local_now().date()
                or finished < started or finished > local_now() + dt.timedelta(seconds=5)):
            raise NeedsAttention("只可重新核验上海时间今天且时间顺序正确的原记录；历史记录不会算成本次成功。")
        state = original.get("state")
        if (state not in {"completed", "report_generated_pending_verification", "needs_attention"}
                or (state == "needs_attention" and original.get("failed_stage") != "finish_confirmation")):
            raise NeedsAttention("原记录尚未进入报告核验阶段，不能当作已完成记录。")
        stored_plan = original.get("run_plan")
        if not isinstance(stored_plan, dict):
            raise NeedsAttention("原记录缺少冻结计划，不能自动归因。")
        path = _owned_evidence_path(stored_plan.get("plan_path", ""), folder)
        if path != folder / "plan" / "plan.json":
            raise NeedsAttention("原计划不属于这份报告证据。")
        plan = run_settings.load_plan(BASE, path)
        if plan != stored_plan:
            raise NeedsAttention("原记录中的冻结计划与证据不一致。")
        target_km = plan["target_distance_m"] / 1000
        before = original.get("before")
        if not _progress_valid(before) or before["today_km"] + target_km > 6.000001:
            raise NeedsAttention("原记录的校园基线无效或超出每日可计分范围。")
        summary = original.get("native_summary")
        if (not isinstance(summary, dict) or not _same_km(summary.get("distance_km"), target_km)
                or not re.fullmatch(r"\d{1,3}:[0-5]\d", str(summary.get("elapsed", "")))
                or not re.fullmatch(r"\d{1,2}:[0-5]\d", str(summary.get("average_pace", "")))
                or original.get("gps_zero_speed_command_succeeded") is not True):
            raise NeedsAttention("原报告、目标或归零证据不完整，不能自动认定完成。")
        minutes, seconds = map(int, summary["elapsed"].split(":"))
        if not 0 < minutes * 60 + seconds <= (finished - started).total_seconds() + 10:
            raise NeedsAttention("原报告时长与该次任务时间不一致。")
        self.result.update(original_result_sha256=hashlib.sha256(data).hexdigest(),
                           original_started_at=original["started_at"], original_finished_at=original["finished_at"],
                           original_state=state, target_distance_m=plan["target_distance_m"],
                           before=before, native_summary=summary)
        return original, plan

    def verify(self):
        try:
            try:
                original, self.plan = self._load_original()
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise NeedsAttention("原记录或冻结证据缺失、不完整；请本人查看原报告，本次不会重新开始。") from exc
            valid_anchor = lambda value: isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))
            old_anchor = original.get("account_fingerprint")
            if self.observe_account and not valid_anchor(old_anchor):
                self.result.update(code="account_attribution_pending", account_identity_verified=False,
                                   message="原记录未保存账号证明，本次未跳转页面；请本人核实该报告，无需重新开始。")
                return 1
            _, self.adb, self.env = environment.load_environment()
            self.check_package()
            # inspect_status must read only the *currently visible* identity.
            # A cached login or the old baseline is never proof of this account.
            if self.observe_account:
                # If interrupted inside the helper, do not claim this invocation
                # was purely observational without navigation.
                self.result.update(read_only=False, observation_navigation=None)
                status = login_helper.observe_result_account(
                    BASE, SERIAL, environment.AVD_NAME, expected_fingerprint=old_anchor,
                    cancelled=lambda: False, lock_token=self.lock_token)
                navigated = bool(status.get("observational_navigation") or status.get("navigation_attempted"))
                self.result.update(observation_navigation=navigated, read_only=not navigated)
                if (status.get("state") != "observed" or status.get("returned_to_school") is not True
                        or status.get("account_fingerprint") != old_anchor):
                    failed = status.get("state") != "observed"
                    raise ObservationAttention(status.get("code", "account_observation_unavailable") if failed else "account_observation_unavailable",
                                               (status.get("message") or "账号观察未完成，原记录保留。") if failed else "账号观察未能确认同账号并返回校园，原记录保留。",
                                               status.get("action", ""))
            else:
                status = login_helper.inspect_status(BASE, SERIAL, environment.AVD_NAME,
                                                     cancelled=lambda: False, lock_token=self.lock_token)
                if status.get("state") != "observed":
                    raise ObservationAttention(status.get("code", "status_unavailable"),
                                               status.get("message") or "当前页面状态未核验，原记录保留。",
                                               status.get("action", ""))
            version = status.get("version")
            if isinstance(version, dict) and (version.get("state") != "verified"
                    or any(version.get(key) != self.result.get("app_version", {}).get(key)
                           for key in ("name", "code") if key in self.result.get("app_version", {}))):
                raise NeedsAttention("检查期间应用版本或兼容状态发生变化，请重新检查；原记录保留。")
            current_anchor = status.get("account_fingerprint")
            progress, _ = self.campus(navigate=False)
            self.screenshot("campus-current")
            target_km = self.plan["target_distance_m"] / 1000
            before = original["before"]
            numbers_match = (_progress_valid(progress)
                             and _same_km(progress["today_km"], before["today_km"] + target_km)
                             and _same_km(progress["total_km"] - before["total_km"], target_km)
                             and _same_km(progress["total_goal_km"], before["total_goal_km"]))
            identity_match = valid_anchor(old_anchor) and valid_anchor(current_anchor) and old_anchor == current_anchor
            if hashlib.sha256(RESULT.read_bytes()).hexdigest() != self.result["original_result_sha256"]:
                raise NeedsAttention("检查期间原记录已变化，本次未复用旧证据，请重新核验。")
            self.result.update(after=progress, campus_numbers_match=numbers_match,
                               account_identity_verified=bool(identity_match))
            if not numbers_match:
                self.result.update(code="campus_increment_pending", message="报告已生成，校园今日与累计增量尚未同时匹配；请稍后在校园页重新核验，无需重新开始。")
            elif not identity_match:
                self.result.update(code="account_attribution_pending", message="校园数字已匹配，但原记录或当前页面缺少同账号证明，暂不能自动归因；请本人核实该报告。")
            else:
                self.result.update(state="verified", code="verified", platform_submission_verified=True,
                                   verified_campus_increment_m=self.plan["target_distance_m"],
                                   message="原报告、同账号及校园本次增量已重新核验；未开始新的跑步。")
        except (Exception, KeyboardInterrupt) as exc:
            self.result.update(state="needs_attention", code=getattr(exc, "code", "verification_unavailable"),
                               message=str(exc) or "核验已取消；原记录保留。", platform_submission_verified=False)
            if getattr(exc, "action", None):
                self.result["action"] = exc.action
        finally:
            self.result["finished_at"] = local_now().isoformat()
            save_json(self.folder / "result-verification.json", self.result)
            save_json(VERIFICATION, self.result)
            print(self.result["message"], flush=True)
            print(json.dumps({key: self.result[key] for key in
                              ("state", "code", "message", "serial", "checked_at", "platform_submission_verified")}
                             | {"result_path": str(VERIFICATION)}, ensure_ascii=False), flush=True)
        return 0 if self.result["state"] == "verified" else 1


def _distance_km(value):
    try:
        return run_settings.parse_distance(value)
    except (ValueError, TypeError) as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def main(argv=None):
    requested_at = time.time()
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="本机单台模拟器一键跑步；默认6公里。")
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--check-only", action="store_true", help="只检查当前校园页，不启动跑步或定位配置")
    operation.add_argument("--verify-result-only", action="store_true", help="只读取原报告与当前校园页，不创建计划、不登录或开始任务")
    parser.add_argument("--observe-account", action="store_true",
                        help="仅配合重新核验：在已核验主页观察‘我的’账号后返回校园，不登录、切换账号或开始任务")
    parser.add_argument("--distance-km", type=_distance_km, default=None,
                        help="本次目标公里数，例如2、3、4、5或6；默认6，不改已保存设置")
    args = parser.parse_args(argv)
    if args.verify_result_only and args.distance_km is not None:
        parser.error("重新核验使用原记录目标，不能另选距离。")
    if args.observe_account and not args.verify_result_only:
        parser.error("--observe-account只能与--verify-result-only同时使用。")
    descriptor = None
    verification_lock = None
    verification_token = None
    try:
        descriptor = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.write(descriptor, str(os.getpid()).encode("ascii"))
        if (BASE / "campus-replay.lock").exists():
            raise NeedsAttention("已有轨迹回放，请先结束该任务。")
        if (BASE / "login.lock").exists():
            raise NeedsAttention("该实例正在登录或保存账号，请完成后再启动任务。")
        if args.verify_result_only:
            verification_lock = BASE / "login.lock"
            verification_token = uuid.uuid4().hex
            guard = os.open(verification_lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(guard, "w", encoding="ascii") as stream:
                json.dump({"pid": os.getpid(), "token": verification_token,
                           "purpose": "result_verification"}, stream)
            if (BASE / "campus-replay.lock").exists():
                raise NeedsAttention("该实例仍有轨迹任务，未读取或改变其结果。")
            return ResultVerifier(lock_token=verification_token, observe_account=args.observe_account).verify()
        return Runner(requested_at=requested_at, target_distance_m=args.distance_km or 6000).run(args.check_only)
    except FileExistsError:
        print("已有一键操作或未处理的会话锁，请先查看原窗口。", flush=True)
        return 1
    except Exception as exc:
        print("启动未完成：" + str(exc), flush=True)
        return 1
    finally:
        if verification_lock is not None and verification_token is not None:
            try:
                value = json.loads(verification_lock.read_text(encoding="ascii"))
                if isinstance(value, dict) and value.get("token") == verification_token and value.get("pid") == os.getpid():
                    verification_lock.unlink()
            except (OSError, ValueError, TypeError):
                pass
        if descriptor is not None:
            os.close(descriptor)
            try:
                if LOCK.read_text(encoding="ascii").strip() == str(os.getpid()):
                    LOCK.unlink()
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
