"""Desktop front end for campus-route distances and per-instance pace settings."""

import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import messagebox, ttk
import uuid

import gps_replay
import run_settings
import android_connection


BASE = Path(__file__).resolve().parent
REPLAY_LOCK = BASE / "campus-replay.lock"
EXPECTED_SERIAL = "emulator-5560"
POINT_LINE = re.compile(r"^\s*([0-9.]+)\s*秒\s+纬度\s+([+-]?[0-9.]+)\s+经度\s+([+-]?[0-9.]+)\s+海拔\s+([+-]?[0-9.]+)")


def default_route():
    return BASE / "campus-track.csv"


def pace_to_speed(value):
    return 1000 / run_settings.parse_pace(value)


def format_duration(seconds):
    minutes, rest = divmod(round(float(seconds), 1), 60)
    return f"{int(minutes)}分{rest:04.1f}秒"


def preview_timing(pace_seconds, distance_m=6000):
    pace = run_settings.parse_pace(pace_seconds)
    distance = run_settings.parse_distance(distance_m)
    return distance * pace / 1000


def find_adb():
    try:
        settings = json.loads((BASE / "local_setup.json").read_text(encoding="utf-8-sig"))
        sdk = Path(os.path.expandvars(settings["sdk_root"])).expanduser().resolve()
        adb = sdk / "platform-tools" / ("adb.exe" if os.name == "nt" else "adb")
        return str(adb) if adb.is_file() else ""
    except (OSError, ValueError, KeyError, TypeError):
        return ""


class ReplayLock:
    """Own only the lock created by this process; never remove another lock."""
    def __init__(self, path):
        self.path = Path(path)
        self.token = uuid.uuid4().hex
        self.owned = False

    def acquire(self):
        descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        identity = os.fstat(descriptor)
        self.owned = True
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump({"owner": "gps_panel", "pid": os.getpid(), "token": self.token}, stream)
                stream.write("\n")
        except BaseException:
            # A failed initial write can leave partial JSON. Remove only the
            # same newly created file, never a replacement belonging to others.
            try:
                current = self.path.lstat()
                if (current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino):
                    self.path.unlink()
                    self.owned = False
            except OSError:
                pass
            raise

    def release(self):
        if not self.owned:
            return
        try:
            actual = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError("无法确认回放锁归属，已保留该锁。") from exc
        if not isinstance(actual, dict) or actual.get("token") != self.token:
            raise RuntimeError("回放锁已被其他任务替换，未删除。")
        self.path.unlink()
        self.owned = False


def logged_point(line):
    match = POINT_LINE.search(line)
    return gps_replay.Point(*(float(value) for value in match.groups())) if match else None


class Panel:
    def __init__(self, root):
        self.root = root
        self.process = None
        self.process_guard = threading.Lock()
        self.worker_thread = None
        self.running = False
        self.checking = False
        self.closing = False
        self.stop_event = threading.Event()
        self.events = queue.Queue()
        self.adb = find_adb()
        initial_error = ""
        try:
            initial_settings = run_settings.load_settings(BASE)
            initial_pace = initial_settings["pace_text"]
            initial_distance = run_settings.format_distance(initial_settings["distance_m"])
        except (OSError, ValueError) as exc:
            initial_pace, initial_distance = "5:20", "6公里"
            initial_error = f"距离或配速配置读取失败，请重新保存：{exc}"
        self.route = tk.StringVar(value=str(default_route()))
        self.pace = tk.StringVar(value=initial_pace)
        self.distance = tk.StringVar(value=initial_distance)
        self.device = tk.StringVar()
        self.summary = tk.StringVar()
        root.title("电脑 GPS 轨迹回放")
        root.geometry("900x590")
        root.minsize(830, 540)
        box = ttk.Frame(root, padding=20)
        box.pack(fill="both", expand=True)
        ttk.Label(box, text="电脑 GPS 轨迹回放", font=("Microsoft YaHei UI", 18, "bold")).pack(anchor="w")
        ttk.Label(box, text="本实例使用校园田径场路线。按所选距离生成回放，配速同步调整时间和GPS速度；应用需手动选择相同距离并操作。", wraplength=850).pack(anchor="w", pady=(6, 14))
        row = ttk.Frame(box)
        row.pack(fill="x")
        ttk.Label(row, text="校园路线").pack(side="left")
        ttk.Entry(row, textvariable=self.route, state="readonly").pack(side="left", fill="x", expand=True, padx=(12, 0))
        ttk.Label(box, textvariable=self.summary, wraplength=850).pack(anchor="w", pady=10)
        pace_row = ttk.Frame(box)
        pace_row.pack(fill="x", pady=(0, 6))
        ttk.Label(pace_row, text="配速（分:秒/km）").pack(side="left")
        self.pace_entry = ttk.Entry(pace_row, textvariable=self.pace, width=8)
        self.pace_entry.pack(side="left", padx=10)
        ttk.Label(pace_row, text="距离").pack(side="left", padx=(4, 0))
        self.distance_entry = ttk.Combobox(pace_row, textvariable=self.distance, state="readonly", width=7,
                                          values=[run_settings.format_distance(value) for value in run_settings.DISTANCE_CHOICES_M])
        self.distance_entry.pack(side="left", padx=10)
        self.save_button = ttk.Button(pace_row, text="保存设置", command=self.save_pace)
        self.save_button.pack(side="left")
        ttk.Label(pace_row, text="配速范围 3:18—10:00", wraplength=220).pack(side="left", padx=12)
        devices = ttk.Frame(box)
        devices.pack(fill="x", pady=6)
        ttk.Label(devices, text="模拟器").pack(side="left")
        self.combo = ttk.Combobox(devices, textvariable=self.device, state="readonly", width=28)
        self.combo.pack(side="left", padx=20)
        self.refresh_button = ttk.Button(devices, text="刷新连接", command=self.refresh)
        self.refresh_button.pack(side="left")
        actions = ttk.Frame(box)
        actions.pack(fill="x", pady=12)
        self.start_button = ttk.Button(actions, text="开始 GPS 回放", command=self.start)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(actions, text="停止回放", command=self.stop, state="disabled")
        self.stop_button.pack(side="left", padx=12)
        ttk.Label(actions, text="本次开始后锁定距离和配速；结束时尝试将速度归零。").pack(side="left")
        self.log = tk.Text(box, height=12, state="disabled", wrap="word")
        self.log.pack(fill="both", expand=True)
        self.pace.trace_add("write", lambda *_args: self.preview())
        self.distance.trace_add("write", lambda *_args: self.preview())
        self.preview()
        if initial_error:
            self.write(initial_error)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(100, self.poll)
        root.after(200, self.refresh)

    def write(self, line):
        self.log.configure(state="normal")
        self.log.insert("end", line.rstrip() + "\n")
        if int(self.log.index("end-1c").split(".")[0]) > 220:
            self.log.delete("1.0", "30.0")
        self.log.see("end")
        self.log.configure(state="disabled")

    def busy(self):
        return self.running or REPLAY_LOCK.exists() or (BASE / "oneclick-run.lock").exists()

    def preview(self):
        try:
            pace = run_settings.parse_pace(self.pace.get())
            distance = run_settings.parse_distance(self.distance.get())
            target = preview_timing(pace, distance)
            self.summary.set(f"目标{run_settings.format_distance(distance)}预计 {format_duration(target)}；路线保留少量余量，实际用时以应用为准。")
            return pace, distance
        except (OSError, ValueError) as exc:
            self.summary.set(str(exc))
            return None

    def save_pace(self, announce=True):
        if self.busy():
            messagebox.showinfo("暂时不能修改", "本实例已有任务，请结束后再改距离或配速。", parent=self.root)
            return None
        try:
            distance = run_settings.parse_distance(self.distance.get())
            settings = run_settings.save_settings(BASE, self.pace.get(), distance_m=distance)
            self.pace.set(settings["pace_text"])
            self.distance.set(run_settings.format_distance(settings["distance_m"]))
            self.preview()
            if announce:
                self.write("设置已保存：" + run_settings.format_distance(settings["distance_m"]) + "，" + settings["pace_text"] + "/km。")
            return settings
        except (OSError, ValueError) as exc:
            messagebox.showerror("设置未保存", str(exc), parent=self.root)
            return None

    def refresh(self):
        if self.checking or self.running or self.closing:
            return
        self.adb = find_adb()
        if not self.adb:
            self.write("未找到安卓连接工具，请先启动本实例模拟器。")
            return
        self.checking = True
        self.refresh_button.configure(state="disabled")
        adb = self.adb
        def work():
            try:
                settings = json.loads((BASE / "local_setup.json").read_text(encoding="utf-8-sig"))
                if f"emulator-{int(settings['console_port'])}" != EXPECTED_SERIAL:
                    raise ValueError("本实例的设备编号与面板配置不一致。")
                android_connection.wait_ready(adb, EXPECTED_SERIAL, expected_avd=settings["avd_name"],
                                              timeout=20, cancelled=lambda: self.closing,
                                              on_status=lambda state: self.events.put(("log", state["message"])))
                self.events.put(("devices", [EXPECTED_SERIAL]))
            except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
                self.events.put(("error", str(exc)))
            finally:
                self.events.put(("checked", None))
        threading.Thread(target=work, daemon=True).start()

    def start(self):
        if self.running or self.closing:
            return
        if self.busy():
            messagebox.showinfo("已有回放会话", "本实例已有一键或回放任务，不能同时开始另一回放。", parent=self.root)
            return
        if not self.adb or not self.device.get():
            messagebox.showinfo("先启动模拟器", "请启动对应模拟器，再点击刷新连接。", parent=self.root)
            return
        if self.device.get() != EXPECTED_SERIAL:
            messagebox.showerror("设备不匹配", "此面板只能操作本实例模拟器。", parent=self.root)
            return
        settings = self.save_pace(announce=False)
        if settings is None:
            return
        pace, distance = settings["pace_seconds_per_km"], settings["distance_m"]
        lock = ReplayLock(REPLAY_LOCK)
        try:
            lock.acquire()
            if (BASE / "oneclick-run.lock").exists():
                lock.release()
                raise ValueError("一键任务刚刚开始，请等待它结束。")
        except (OSError, ValueError, RuntimeError) as exc:
            messagebox.showerror("无法开始回放", str(exc), parent=self.root)
            return
        self.running = True
        self.stop_event.clear()
        self.set_controls()
        self.write("已锁定本次距离 " + run_settings.format_distance(distance) + "、配速 " + run_settings.format_pace(pace) + "，正在生成回放路线。")
        self.worker_thread = threading.Thread(target=self.replay_worker, args=(pace, self.adb, self.device.get(), lock, distance), daemon=False)
        try:
            self.worker_thread.start()
        except RuntimeError as exc:
            self.running = False
            try:
                lock.release()
            except (OSError, RuntimeError) as cleanup:
                self.write(str(cleanup))
            self.set_controls()
            messagebox.showerror("无法开始回放", str(exc), parent=self.root)

    def replay_worker(self, pace, adb, serial, lock, distance_m=None):
        process, points, last_point = None, None, None
        errors = []
        return_code = None
        child_stopped = True
        try:
            plan = run_settings.build_plan(BASE, pace_seconds=pace, target_distance_m=distance_m)
            points = gps_replay.load_route(Path(plan["route_path"]))
            self.events.put(("log", f"本次{run_settings.format_distance(plan['target_distance_m'])}，配速 {plan['pace_text']}，回放 {format_duration(plan['replay_duration_seconds'])}。"))
            if self.stop_event.is_set():
                return_code = 0
                return
            args = [sys.executable, "-u", str(BASE / "gps_replay.py"), plan["route_path"],
                    "--play", "--device", serial, "--adb", adb,
                    "--speed-mps", str(plan["speed_mps"]), "--satellites", "8"]
            environment = os.environ.copy()
            environment["PYTHONUTF8"] = "1"
            environment["PYTHONIOENCODING"] = "utf-8"
            with self.process_guard:
                process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                           text=True, encoding="utf-8", errors="replace", env=environment,
                                           cwd=str(BASE), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self.process = process
                if self.stop_event.is_set():
                    process.terminate()
            for line in process.stdout:
                point = logged_point(line)
                if point is not None:
                    last_point = point
                self.events.put(("log", line))
            return_code = process.wait()
            if return_code and not self.stop_event.is_set():
                errors.append(f"回放子进程退出，状态 {return_code}。")
        except Exception as exc:
            errors.append(str(exc))
        finally:
            if process is not None:
                try:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            process.kill()  # Only the Popen child created by this session.
                            process.wait(timeout=10)
                except (OSError, subprocess.SubprocessError) as exc:
                    errors.append("回放子进程未能确认退出：" + str(exc))
                child_stopped = process.poll() is not None
            with self.process_guard:
                self.process = None
            if child_stopped:
                if points is not None:
                    point = last_point if last_point is not None else points[0]
                    try:
                        gps_replay.run_adb(gps_replay.geo_command(adb, serial, point, speed_mps=0, satellites=8))
                        self.events.put(("log", "已在最后回放位置发送速度归零。"))
                    except (OSError, ValueError, RuntimeError) as exc:
                        errors.append("速度归零失败：" + str(exc))
                try:
                    lock.release()
                except (OSError, RuntimeError) as exc:
                    errors.append(str(exc))
            else:
                errors.append("子进程状态不明，已保留回放锁以阻止其他任务。")
            self.events.put(("done", {"return_code": return_code, "errors": errors, "stopped": self.stop_event.is_set()}))

    def stop(self):
        if not self.running:
            return
        self.stop_event.set()
        with self.process_guard:
            process = self.process
            if process is not None and process.poll() is None:
                try:
                    process.terminate()
                except OSError as exc:
                    self.write("正在等待回放退出：" + str(exc))
        self.write("正在停止，等待子进程退出、速度归零和释放本次锁……")
        self.stop_button.configure(state="disabled")

    def set_controls(self):
        blocked = self.busy() or self.closing
        self.pace_entry.configure(state="disabled" if blocked else "normal")
        self.distance_entry.configure(state="disabled" if blocked else "readonly")
        self.save_button.configure(state="disabled" if blocked else "normal")
        self.start_button.configure(state="disabled" if blocked else "normal")
        self.stop_button.configure(state="normal" if self.running and not self.stop_event.is_set() else "disabled")
        self.refresh_button.configure(state="disabled" if self.running or self.checking or self.closing else "normal")
        self.combo.configure(state="disabled" if self.running or self.closing else "readonly")

    def poll(self):
        while True:
            try:
                event, value = self.events.get_nowait()
            except queue.Empty:
                break
            if event == "devices":
                self.combo["values"] = value
                preferred = os.environ.get("ANDROID_SERIAL") or self.device.get()
                self.device.set(preferred if preferred in value else (value[0] if value else ""))
                self.write("已找到模拟器：" + ", ".join(value) if value else "未检测到本实例模拟器，请先启动对应窗口。")
            elif event in ("log", "error"):
                self.write(value)
            elif event == "checked":
                self.checking = False
            elif event == "done":
                self.running = False
                if value["errors"]:
                    self.write("\n".join(value["errors"]))
                else:
                    self.write("回放已停止并完成清理。" if value["stopped"] else "回放完成，已发送零速并释放本次锁。")
        if self.closing and not self.running and (self.worker_thread is None or not self.worker_thread.is_alive()):
            self.root.destroy()
            return
        self.set_controls()
        self.root.after(100, self.poll)

    def close(self):
        if self.closing:
            return
        self.closing = True
        self.stop()
        self.set_controls()
        self.write("正在完成清理后关闭窗口，请稍候。")


if __name__ == "__main__":
    window = tk.Tk()
    Panel(window)
    window.mainloop()
