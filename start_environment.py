"""Start the configured official Android Emulator, then the local GPS panel."""

import argparse
from contextlib import contextmanager, nullcontext
import datetime
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time

import android_connection
import login_helper


BASE = Path(__file__).resolve().parent
SETTINGS = BASE / "local_setup.json"
LOG_PATH = BASE / "setup-cache" / "emulator-launch.log"
REPLAY_LOCK = BASE / "campus-replay.lock"
GNSS_HELPER = BASE / "gnss_service_experiment.py"
GNSS_DIAGNOSTIC_LOG = BASE / "setup-cache" / "gnss-startup-diagnostic.log"
GNSS_HELPER_TIMEOUT_SECONDS = 180
GNSS_MAX_ATTEMPTS = 2
GNSS_ASSETS = (BASE / "gps_replay.py",) + tuple(BASE / "setup-cache" / name for name in (
    "gnss-service.ranchu.original", "gnss-service.ranchu.validfix-test",
    "gnss-validfix-test-manifest.json", "remount-gnss-bind-x86_64",
))
AVD_NAME = "Codex_GPS_Test_API35"
CONSOLE_PORT = 5560
BOOT_TIMEOUT_SECONDS = 180
POLL_SECONDS = 3
HIDDEN_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


class StartupError(Exception):
    """A startup problem that can be explained without a Python traceback."""

    def __init__(self, message, *, code=None, diagnostic_log=None):
        super().__init__(message)
        self.code = code
        self.diagnostic_log = diagnostic_log


def configure_console():
    # The accompanying CMD switches its own console to UTF-8. This also makes
    # direct Python invocation and redirected output predictable on Windows.
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def log_message(message):
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as log:
        log.write(f"[{datetime.datetime.now().isoformat(timespec='seconds')}] {message}\n")


def load_environment():
    try:
        settings = json.loads(SETTINGS.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise StartupError(f"无法读取本机配置：{SETTINGS}\n{exc}") from exc
    sdk_value = settings.get("sdk_root") if isinstance(settings, dict) else None
    if not isinstance(sdk_value, str) or not sdk_value.strip():
        raise StartupError("本机配置缺少 sdk_root，请先完成模拟器配置。")
    sdk_root = Path(os.path.expandvars(sdk_value)).expanduser().resolve()
    emulator = sdk_root / "emulator" / ("emulator.exe" if os.name == "nt" else "emulator")
    adb = sdk_root / "platform-tools" / ("adb.exe" if os.name == "nt" else "adb")
    for tool in (emulator, adb):
        if not tool.is_file():
            raise StartupError(f"未找到必需组件：{tool}\n请先完成模拟器配置。")
    avd_home = Path.home() / ".android" / "avd"
    if not (avd_home / f"{AVD_NAME}.ini").is_file():
        raise StartupError(f"尚未创建模拟设备：{AVD_NAME}\n应有配置：{avd_home / (AVD_NAME + '.ini')}")
    env = os.environ.copy()
    env["ANDROID_HOME"] = str(sdk_root)
    env["ANDROID_SDK_ROOT"] = str(sdk_root)
    env["ANDROID_AVD_HOME"] = str(avd_home)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PATH"] = os.pathsep.join((str(adb.parent), str(emulator.parent), env.get("PATH", "")))
    return emulator, adb, env


def adb_command(adb, env, *args, timeout=10):
    """Use the configured SDK and this instance only, with safe read retries."""
    serial = f"emulator-{CONSOLE_PORT}"
    if len(args) < 3 or args[:2] != ("-s", serial):
        raise StartupError("安卓连接请求与本实例编号不符，未发送命令。", code="wrong_device")
    try:
        return android_connection.execute(
            adb, serial, list(args[2:]), env=env, expected_avd=AVD_NAME,
            timeout=timeout, read_only=True,
        ).decode("utf-8", "replace")
    except android_connection.ConnectionError as exc:
        raise StartupError(exc.message, code=exc.code) from None


def port_is_listening(port):
    for host in ("127.0.0.1", "::1"):
        try:
            with socket.create_connection((host, port), timeout=0.3):
                return True
        except OSError:
            pass
    return False


def find_running_emulator(adb, env):
    """Inspect the fixed instance first; unrelated emulators are never queried."""
    serial = f"emulator-{CONSOLE_PORT}"
    try:
        status = android_connection.probe(adb, serial, env=env,
                                          expected_avd=AVD_NAME, timeout=6)
    except android_connection.ConnectionError as exc:
        raise StartupError(exc.message, code=exc.code) from None
    if status["code"] == "wrong_device":
        raise StartupError(status["message"], code="wrong_device")
    if status["code"] in {"adb_unavailable", "permission_denied"}:
        raise StartupError(status["message"], code=status["code"])
    if status["ready"]:
        return serial
    if status["state"] in {"device", "unauthorized", "bootloader", "recovery"}:
        # A responsive but not fully initialized target is not a different AVD.
        # The boot waiter must obtain a stable matching identity before use.
        return serial
    if any(port_is_listening(port) for port in (CONSOLE_PORT, CONSOLE_PORT + 1)):
        log_message("本实例端口已启动，正在等待安卓连接恢复；不会另开或关闭模拟器。")
        return serial
    return None


def launch_emulator(emulator, env):
    command = [str(emulator), "-avd", AVD_NAME, "-port", str(CONSOLE_PORT),
               "-gpu", "auto", "-memory", "3072", "-cores", "4",
               "-no-snapshot", "-no-boot-anim", "-no-audio",
               "-change-locale", "zh-CN", "-timezone", "Asia/Shanghai"]
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("ab") as log:
        process = subprocess.Popen(
            command, cwd=str(BASE), env=env, stdin=subprocess.DEVNULL,
            stdout=log, stderr=subprocess.STDOUT, creationflags=HIDDEN_CONSOLE,
        )
    return process


def wait_until_booted(adb, env, serial, process=None):
    def check_process():
        if process is not None and process.poll() is not None:
            raise StartupError(f"模拟器已退出，退出代码：{process.returncode}。", code="emulator_exited")
        return False

    def status_changed(status):
        if status["code"] != "connected":
            print(status["message"], flush=True)

    if serial != f"emulator-{CONSOLE_PORT}":
        raise StartupError("启动设备编号与本实例不一致。", code="wrong_device")
    try:
        android_connection.wait_ready(
            adb, serial, env=env, expected_avd=AVD_NAME,
            timeout=BOOT_TIMEOUT_SECONDS, stable_samples=2, interval=POLL_SECONDS,
            cancelled=check_process, on_status=status_changed, require_boot=True,
        )
        check_process()
    except android_connection.ConnectionError as exc:
        raise StartupError(exc.message, code=exc.code) from None


def _diagnostic_text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value if isinstance(value, str) else ""


def _record_gnss_attempt(serial, attempt, code, stdout="", stderr=""):
    GNSS_DIAGNOSTIC_LOG.parent.mkdir(parents=True, exist_ok=True)
    with GNSS_DIAGNOSTIC_LOG.open("a", encoding="utf-8") as stream:
        stream.write(f"\n[{datetime.datetime.now().isoformat(timespec='seconds')}] "
                     f"serial={serial} attempt={attempt} returncode={code}\n")
        stream.write("stdout:\n" + _diagnostic_text(stdout) + "\n")
        stream.write("stderr:\n" + _diagnostic_text(stderr) + "\n")
        stream.flush()


def _gnss_failure(message, code):
    advice = {
        "transport_unavailable": "请等待模拟器连接稳定后，在管理器点击“检查并修复”再试。",
        "wrong_device": "请使用对应模拟器入口，确认设备名称和端口一致。",
        "busy": "请先结束对应实例的登录或运行任务。",
        "unsafe_state": "检测到未经确认的定位状态，请保留当前设备并查看诊断记录。",
        "verification_failed": "定位文件或运行状态未通过核验，请查看诊断记录后处理。",
        "helper_timeout": "定位检查超时，请保留当前设备，在管理器点击“检查并修复”重新检查。",
        "interrupted": "定位检查被中止，请在管理器点击“检查并修复”重新检查。",
    }.get(code, "请查看诊断记录，确认原因后再使用“检查并修复”。")
    return StartupError(f"定位检查未完成：{message}\n{advice}\n定位诊断：{GNSS_DIAGNOSTIC_LOG}",
                        code=code, diagnostic_log=str(GNSS_DIAGNOSTIC_LOG))


def ensure_local_gnss(env, serial, *, before_attempt=None):
    """Verify a structured helper result; only explicit reconnect failures retry."""
    if serial != f"emulator-{CONSOLE_PORT}":
        raise _gnss_failure("设备编号与本实例配置不一致。", "wrong_device")
    if REPLAY_LOCK.exists():
        raise _gnss_failure("已有校园路线回放会话，未更改定位配置。", "busy")
    if not GNSS_HELPER.is_file() or not all(asset.is_file() for asset in GNSS_ASSETS):
        raise _gnss_failure("定位工具或必要文件缺失，未启动后续任务。", "missing_assets")
    print("正在检查本实例定位与连接状态……", flush=True)
    for attempt in range(1, GNSS_MAX_ATTEMPTS + 1):
        if REPLAY_LOCK.exists():
            raise _gnss_failure("本实例刚启动了校园路线回放，未更改定位配置。", "busy")
        if before_attempt is not None:
            before_attempt()
        log_message(f"定位检查 --ensure，第{attempt}次；诊断：{GNSS_DIAGNOSTIC_LOG}")
        try:
            result = subprocess.run(
                [sys.executable, "-u", str(GNSS_HELPER), "--ensure"],
                cwd=str(BASE), env=env, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=GNSS_HELPER_TIMEOUT_SECONDS, creationflags=HIDDEN_CONSOLE,
            )
        except subprocess.TimeoutExpired as exc:
            _record_gnss_attempt(serial, attempt, "timeout", exc.stdout, exc.stderr)
            raise _gnss_failure("定位兼容工具未在限定时间内返回。", "helper_timeout") from None
        except OSError as exc:
            _record_gnss_attempt(serial, attempt, "launch_error", stderr=str(exc))
            raise _gnss_failure("无法启动本机定位兼容工具。", "helper_launch_failed") from None
        _record_gnss_attempt(serial, attempt, result.returncode, result.stdout, result.stderr)
        try:
            payload = json.loads(result.stdout)
            if (not isinstance(payload, dict) or type(payload.get("ok")) is not bool
                    or not isinstance(payload.get("code"), str)
                    or not isinstance(payload.get("message"), str)
                    or not isinstance(payload.get("action"), str)
                    or type(payload.get("retryable")) is not bool):
                raise ValueError()
        except (ValueError, TypeError):
            raise _gnss_failure("定位工具没有返回可核验的检查结果。", "invalid_helper_result") from None
        if (result.returncode == 0 and payload["ok"] is True and payload["code"] == "ok"
                and payload.get("active") is True and payload.get("phase") == "active"
                and payload.get("adbd_restored") is True):
            log_message("定位检查完成；已核验生效状态与连接权限恢复。")
            print("定位检查完成，连接权限已恢复。", flush=True)
            return payload
        if (result.returncode != 0 and payload["ok"] is False
                and payload["code"] == "transport_unavailable" and payload["retryable"] is True
                and attempt < GNSS_MAX_ATTEMPTS):
            print("定位检查遇到连接短暂中断，正在进行一次有限恢复检查……", flush=True)
            time.sleep(2)
            continue
        code = payload["code"] if payload["ok"] is False else "verification_failed"
        message = payload["message"].strip() if payload["ok"] is False else "定位生效状态或连接权限恢复未通过核验。"
        raise _gnss_failure(message or "定位工具报告检查失败。", code)


def _repair_idle():
    for name in ("oneclick-run.lock", "campus-replay.lock", "login.lock"):
        if (BASE / name).exists():
            raise StartupError("本实例已有登录或运行任务，请等待完成后再修复定位。", code="busy")


@contextmanager
def _repair_guard():
    """Use the shared login lock so other UI automation cannot race repair."""
    _repair_idle()
    path = BASE / "login.lock"
    token = secrets.token_hex(16)
    identity = None
    try:
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            raise StartupError("本实例已有登录或定位修复，请等待完成。", code="busy") from None
        info = os.fstat(descriptor)
        identity = (info.st_dev, info.st_ino)
        with os.fdopen(descriptor, "w", encoding="ascii") as stream:
            json.dump({"pid": os.getpid(), "token": token, "operation": "gnss_repair"}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        _repair_no_run_lock()
        yield
    finally:
        if identity is not None:
            try:
                info = path.lstat()
                if ((info.st_dev, info.st_ino) == identity
                        and json.loads(path.read_text(encoding="ascii")).get("token") == token):
                    path.unlink()
            except (OSError, ValueError, TypeError, AttributeError):
                pass


def _repair_no_run_lock():
    if any((BASE / name).exists() for name in ("oneclick-run.lock", "campus-replay.lock")):
        raise StartupError("本实例刚启动了运行任务，已停止定位修复。", code="busy")


def _repair_native_guard(adb, env, serial):
    _repair_no_run_lock()
    if serial != f"emulator-{CONSOLE_PORT}":
        raise StartupError("当前设备编号与本实例不一致，未修复定位。", code="wrong_device")
    text = adb_command(adb, env, "-s", serial, "shell", "dumpsys", "activity", "activities", timeout=15)
    if login_helper._running_in_stack(text):
        raise StartupError("应用仍有跑步进行中或暂停的记录，请本人处理后再修复定位。", code="busy")
    if not login_helper._resumed(text)[0]:
        raise StartupError("无法确认当前应用页面，未修复定位；请检查模拟器后重试。", code="unknown_activity")
    _repair_no_run_lock()


def open_panel(env, serial):
    panel = BASE / "gps_panel.py"
    if not panel.is_file():
        raise StartupError(f"模拟器已经就绪，但找不到操作面板：{panel}")
    panel_env = env.copy()
    panel_env["ANDROID_SERIAL"] = serial
    with LOG_PATH.open("ab") as log:
        subprocess.Popen(
            [sys.executable, str(panel)], cwd=str(BASE), env=panel_env,
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            creationflags=HIDDEN_CONSOLE,
        )


def main(argv=None):
    configure_console()
    parser = argparse.ArgumentParser(description="启动本机 Android 官方模拟器与轨迹回放面板。")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--emulator-only", action="store_true", help="只启动模拟器，不打开轨迹回放面板")
    mode.add_argument("--repair-only", action="store_true", help="只启动并检查恢复定位，不打开面板、登录或开始跑步")
    args = parser.parse_args(argv)
    try:
        with _repair_guard() if args.repair_only else nullcontext():
            log_message("开始检查本机安卓模拟环境。")
            emulator, adb, env = load_environment()
            serial = find_running_emulator(adb, env)
            process = None
            if serial:
                print(f"找到已运行的 {AVD_NAME}（{serial}），正在检查启动状态……", flush=True)
            else:
                print("正在打开安卓模拟器，首次启动可能需要几分钟……", flush=True)
                process = launch_emulator(emulator, env)
                serial = f"emulator-{CONSOLE_PORT}"
            wait_until_booted(adb, env, serial, process)
            print(f"安卓模拟器已就绪（{serial}）。", flush=True)
            log_message(f"启动完成：{serial}")
            if args.repair_only:
                ensure_local_gnss(env, serial,
                                  before_attempt=lambda: _repair_native_guard(adb, env, serial))
                print("本实例定位已检查并恢复；未启动跑步。", flush=True)
            elif not args.emulator_only:
                ensure_local_gnss(env, serial)
                open_panel(env, serial)
                print("已打开轨迹回放操作面板。", flush=True)
        return 0
    except (StartupError, OSError, ValueError) as exc:
        try:
            log_message(f"启动未完成：{exc}")
        except OSError:
            pass
        print(f"启动未完成：{exc}\n诊断日志：{LOG_PATH}", file=sys.stderr, flush=True)
        return 1
    except KeyboardInterrupt:
        print(f"已停止等待。可在模拟器窗口查看状态。\n诊断日志：{LOG_PATH}", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
