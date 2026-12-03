"""Temporary, reversible GNSS metadata diagnostic for one owned userdebug AVD."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import shutil
import sys
import time

import gps_replay


BASE = Path(__file__).resolve().parent
CACHE = BASE / "setup-cache"
STATE = CACHE / "gnss-service-experiment.json"
LOCK = CACHE / "gnss-service-experiment.lock"
CAMPUS_LOCK = BASE / "campus-replay.lock"
ORIGINAL = CACHE / "gnss-service.ranchu.original"
PATCHED = CACHE / "gnss-service.ranchu.validfix-test"
MANIFEST = CACHE / "gnss-validfix-test-manifest.json"
MOUNT_PROBE = CACHE / "remount-gnss-bind-x86_64"
MOUNT_PROBE_SHA = "b2cf583012b6b5fb7a1b9d52ea16c3308482c8c566616513dbcd44186fdaa2a1"
REMOTE_MOUNT_PROBE = "/data/local/tmp/codex-remount-gnss-bind"
OWNER = "codex.gnss_service_experiment.v1"
SERIAL = "emulator-5560"
AVD = "Codex_GPS_Test_API35"
STOCK = "/vendor/bin/hw/android.hardware.gnss-service.ranchu"
REMOTE = "/data/local/tmp/codex-gnss-validfix-test"
SERVICE = "vendor.gnss.ranchu"
PROCESS = "android.hardware.gnss-service.ranchu"
STOCK_SHA = "08dd0d569f100d998eb22f137e08bcf7726591964785a811c0af67e5264060d5"
PATCHED_SHA = "b5ee444ed1f108a9e82a9d222dcdc7714fc9c4043fdf62ba39edd2ed497d70ed"
CONNECT_TIMEOUT = 20.0
OPERATION_BUDGET = 100.0
RESTORE_BUDGET = 35.0
STABLE_PROBES = 2


class TransportUnavailable(RuntimeError):
    """A bounded, retryable connection failure; no VM restart is requested."""


class WrongDeviceError(ValueError):
    pass


class BusyError(ValueError):
    pass


class UnsafeStateError(ValueError):
    pass


def transport_error(error):
    text = str(error).lower()
    return (bool(re.search(r"\bdevice\b[^\n]*\bnot found\b", text)) or any(value in text for value in (
        "device offline", "device not found", "no devices/emulators found",
        "transport error", "transport is closing", "connection reset", "connection refused",
        "error: closed", "device still authorizing", "操作超过", "timed out",
    ))) and not any(value in text for value in ("no such file", "command not found", "unauthorized"))


def log_detail(label, error):
    """Keep detailed platform failures local; stdout remains one JSON result."""
    try:
        CACHE.mkdir(parents=True, exist_ok=True)
        with (CACHE / "gnss-service-experiment.log").open("a", encoding="utf-8") as stream:
            stream.write(time.strftime("%Y-%m-%d %H:%M:%S ") + label + ": "
                         + type(error).__name__ + ": " + str(error) + "\n")
    except OSError:
        pass


def read_state():
    if not STATE.exists():
        return {}
    result = json.loads(STATE.read_text(encoding="utf-8"))
    if not isinstance(result, dict):
        raise ValueError("Experiment state must be a JSON object.")
    return result


def save(state):
    CACHE.mkdir(parents=True, exist_ok=True)
    temporary = STATE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(STATE)


def state_history(state):
    history = state.get("history", [])
    if not isinstance(history, list):
        raise ValueError("Experiment history must be a list.")
    snapshot = {key: value for key, value in state.items() if key != "history"}
    return [*history, snapshot] if snapshot else list(history)


def verify_assets():
    original, patched = ORIGINAL.read_bytes(), PATCHED.read_bytes()
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    if hashlib.sha256(original).hexdigest() != STOCK_SHA or hashlib.sha256(patched).hexdigest() != PATCHED_SHA:
        raise ValueError("Local GNSS binary hash mismatch.")
    changes = [(index, a, b) for index, (a, b) in enumerate(zip(original, patched)) if a != b]
    if len(original) != len(patched) or changes != [(0xD10F, 8, 12)]:
        raise ValueError("Patch is not the approved single-byte change.")
    expected = {"original_sha256": STOCK_SHA, "patched_sha256": PATCHED_SHA,
                "offset": 0xD10F, "original_flag": 8, "experimental_flag": 12}
    if any(manifest.get(key) != value for key, value in expected.items()):
        raise ValueError("Local patch manifest does not match the approved experiment.")
    if hashlib.sha256(MOUNT_PROBE.read_bytes()).hexdigest() != MOUNT_PROBE_SHA:
        raise ValueError("Fixed-target mount probe hash mismatch.")


def parse_mounts(text):
    result = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 10 or "-" not in fields:
            continue
        separator = fields.index("-")
        if separator + 2 >= len(fields):
            continue
        result.append({"id": fields[0], "root": fields[3], "point": fields[4],
                       "options": fields[5].split(","),
                       "fstype": fields[separator + 1], "source": fields[separator + 2]})
    return result


class Experiment:
    def __init__(self, adb):
        self.adb = adb
        self.state = None
        self.root_attempted = False
        self.adb_root_to_restore = None
        self.expected_uid = None
        self.deadline = time.monotonic() + OPERATION_BUDGET

    def call(self, *args, timeout=20):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TransportUnavailable("GNSS operation connection budget exhausted.")
        try:
            return gps_replay.run_adb([self.adb, "-s", SERIAL, *args], timeout=min(timeout, remaining))
        except RuntimeError as exc:
            operation = " ".join(args[:2])
            raise RuntimeError(f"{operation}: {exc}") from exc

    def shell(self, *args):
        read_only = (args[:1] in (("getprop",), ("sha256sum",), ("pidof",))
                     or args == ("cat", "/proc/self/mountinfo")
                     or args == ("ls", "-Zd", STOCK)
                     or args == ("id", "-u"))
        for attempt in range(2 if read_only else 1):
            try:
                return self.call("shell", *args)
            except RuntimeError as exc:
                if not read_only or not transport_error(exc):
                    raise
                log_detail("read transport interrupted", exc)
                if attempt:
                    raise TransportUnavailable("Safe read failed after reconnect.") from exc
                self.wait_stable(expected_uid=self.expected_uid)

    def identity(self):
        names = [line.strip() for line in self.call("emu", "avd", "name", timeout=3).splitlines()
                 if line.strip() and line.strip() != "OK"]
        if names != [AVD]:
            raise WrongDeviceError("Wrong AVD; this tool only supports the fixed owned test AVD.")

    def wait_stable(self, expected_uid=None, timeout=CONNECT_TIMEOUT):
        """Require repeated fixed-device identity and shell UID, not an old transport.

        Only these read probes are retried. In particular no push, mount, service
        mutation or root request is replayed when its response was lost.
        """
        if expected_uid not in (None, "0", "2000"):
            raise ValueError("Unexpected expected shell UID.")
        until = min(self.deadline, time.monotonic() + timeout)
        stable, previous, last_error = 0, None, None
        for _ in range(60):
            remaining = until - time.monotonic()
            if remaining <= 0:
                break
            try:
                state = self.call("get-state", timeout=min(3, remaining)).strip()
                if state != "device":
                    raise TransportUnavailable("Fixed serial transport is not ready.")
                self.identity()
                uid = self.call("shell", "id", "-u", timeout=min(3, max(.1, until - time.monotonic()))).strip()
                if uid not in ("0", "2000"):
                    raise UnsafeStateError("Unexpected shell UID; refusing privilege changes.")
                if expected_uid is not None and uid != expected_uid:
                    stable, previous = 0, None
                else:
                    stable = stable + 1 if previous == uid else 1
                    previous = uid
                    if stable >= STABLE_PROBES:
                        self.expected_uid = uid
                        return uid
            except WrongDeviceError:
                raise
            except RuntimeError as exc:
                if not isinstance(exc, TransportUnavailable) and not transport_error(exc):
                    raise
                last_error, stable, previous = exc, 0, None
            delay = min(.4, max(0, until - time.monotonic()))
            if delay:
                time.sleep(delay)
        raise TransportUnavailable("Fixed device shell did not become stable in time.") from last_error

    def mounts(self):
        return parse_mounts(self.shell("cat", "/proc/self/mountinfo"))

    def target_mount(self):
        matches = [entry for entry in self.mounts() if entry["point"] == STOCK]
        if len(matches) > 1:
            raise ValueError("Stacked target mounts are ambiguous; refusing to change them.")
        return matches[0] if matches else None

    def remote_hash(self, path):
        output = self.shell("sha256sum", path).split()
        if not output or not re.fullmatch(r"[0-9a-fA-F]{64}", output[0]):
            raise ValueError("GNSS hash command returned an invalid digest.")
        return output[0].lower()

    def runtime(self, expected=None):
        pid = self.shell("pidof", "-s", PROCESS).strip()
        if not re.fullmatch(r"[1-9][0-9]*", pid):
            raise ValueError("Could not identify exactly one running GNSS HAL PID.")
        # Only a validated decimal PID is inserted into this fixed /proc path.
        digest = self.remote_hash("/proc/" + pid + "/exe")
        service_state = self.shell("getprop", "init.svc." + SERVICE).strip()
        if service_state and service_state != "running":
            raise ValueError("GNSS init service is not running: " + service_state)
        if expected is not None and digest != expected:
            raise ValueError("Running HAL executable hash does not match; the bind mount may be in a different namespace.")
        return {"pid": int(pid), "exe_sha256": digest, "init_service_property": service_state}

    def root(self):
        uid = self.wait_stable()
        if self.shell("getprop", "ro.debuggable").strip() != "1":
            raise ValueError("This diagnostic requires an owned debuggable AVD.")
        self.root_attempted = True
        if self.state is not None:
            target = self.state["original_adb_root"] if self.adb_root_to_restore is None else self.adb_root_to_restore
            self.state.update(adbd_restored=False, pending_adb_root_restore=target)
            save(self.state)
        if uid == "0":
            return  # Nested ensure -> start must not request another adbd restart.
        self.expected_uid = None
        try:
            self.call("root")
        except RuntimeError as exc:
            if not transport_error(exc):
                raise
            log_detail("root response lost; verifying without replaying root", exc)
        self.wait_stable(expected_uid="0")

    def restore_adbd(self):
        if not self.root_attempted or self.state is None:
            return
        self.deadline = max(self.deadline, time.monotonic() + RESTORE_BUDGET)
        target_root = self.state["original_adb_root"] if self.adb_root_to_restore is None else self.adb_root_to_restore
        uid = self.wait_stable()
        if target_root != "1":
            if uid != "2000":
                self.expected_uid = None
                try:
                    self.call("unroot")
                except RuntimeError as exc:
                    if not transport_error(exc):
                        raise
                    log_detail("unroot response lost; verifying without replaying unroot", exc)
            self.wait_stable(expected_uid="2000")
            if self.shell("getprop", "service.adb.root").strip() == "1":
                raise RuntimeError("adbd still reports root after unroot.")
        else:
            self.wait_stable(expected_uid="0")
        self.state["adbd_restored"] = True
        self.state["adbd_restored_to"] = target_root
        self.state.pop("pending_adb_root_restore", None)
        self.state.pop("adbd_restore_error", None)
        save(self.state)

    def restoration_target(self, state, entered_root):
        # A failed previous cleanup can leave adbd at UID0. That residue is not
        # a fresh user choice to retain root. Successful prior cleanup permits
        # respecting a user who deliberately entered root before this operation.
        if state.get("adbd_restored") is False:
            return state.get("pending_adb_root_restore", state["original_adb_root"])
        return entered_root

    def owned_mount(self, entry):
        if not entry or self.state is None:
            return False
        binding = self.state.get("binding", {})
        return (all(entry.get(key) == binding.get(key) for key in ("root", "source", "fstype"))
                and (self.state.get("mount_id") is None or entry["id"] == self.state["mount_id"]))

    def verify_target(self, expected):
        if self.remote_hash(STOCK) != expected:
            raise ValueError("GNSS target path hash mismatch.")
        return self.runtime(expected)

    def complete_owned_mount(self, entry, *, partial):
        """Finish a recorded interrupted file bind using only verified assets."""
        if not self.owned_mount(entry) or self.remote_hash(STOCK) != PATCHED_SHA:
            raise UnsafeStateError("Unknown target mount or target binary; no mount was modified.")
        service_state = self.shell("getprop", "init.svc." + SERVICE).strip()
        if service_state not in ("", "running", "stopped", "restarting"):
            raise UnsafeStateError("Unexpected GNSS init service state.")
        runtime = None if partial and service_state == "stopped" else self.runtime()
        if runtime is not None and runtime["exe_sha256"] not in (STOCK_SHA, PATCHED_SHA):
            raise UnsafeStateError("Running GNSS executable is unknown; no service or mount was changed.")
        if "nosuid" in entry["options"] or "ro" not in entry["options"]:
            if not partial or not self.state.get("mount_attempted"):
                raise UnsafeStateError("Unexpected active executable mount flags.")
            if self.remote_hash(REMOTE) != PATCHED_SHA or self.remote_hash(REMOTE_MOUNT_PROBE) != MOUNT_PROBE_SHA:
                raise UnsafeStateError("Interrupted mount assets do not match the approved files.")
            sources = [mount for mount in self.mounts()
                       if REMOTE == mount["point"] or REMOTE.startswith(mount["point"].rstrip("/") + "/")]
            if not sources:
                raise UnsafeStateError("Could not verify the interrupted bind source filesystem.")
            source = max(sources, key=lambda item: len(item["point"]))
            # The approved helper remounts exactly the verified file bind. It
            # cannot accept a path or remount the underlying data filesystem.
            if CAMPUS_LOCK.exists():
                raise BusyError("Campus replay started before interrupted bind completion.")
            self.shell(REMOTE_MOUNT_PROBE)
            entry = self.target_mount()
            after_source = next((mount for mount in self.mounts() if mount["point"] == source["point"]), None)
            if (not self.owned_mount(entry) or "nosuid" in entry["options"]
                    or "ro" not in entry["options"] or after_source is None
                    or set(after_source["options"]) != set(source["options"])):
                raise UnsafeStateError("Owned file remount or source filesystem flags could not be verified.")
            self.state["source_filesystem_options_verified"] = after_source["options"]
        if runtime is None or runtime["exe_sha256"] == STOCK_SHA:
            if not partial:
                raise UnsafeStateError("Active owned mount is not running the verified patched executable.")
            if CAMPUS_LOCK.exists():
                raise BusyError("Campus replay started before GNSS service completion.")
            try:
                self.shell("stop", SERVICE)
            finally:
                self.shell("start", SERVICE)
            time.sleep(2)
            runtime = self.verify_target(PATCHED_SHA)
        elif runtime["exe_sha256"] != PATCHED_SHA:
            raise UnsafeStateError("Running GNSS executable is unknown; no service or mount was changed.")
        else:
            runtime = self.verify_target(PATCHED_SHA)
        self.state.update(active=True, phase="active", mount_id=entry["id"],
                          temporary_mount_options=entry["options"], experimental_runtime=runtime,
                          recovery_succeeded=True,
                          ensure_action="completed_owned_partial" if partial else "verified_active")
        for key in ("error", "recovery_error", "adbd_restore_error"):
            self.state.pop(key, None)
        save(self.state)

    def recover_stock(self):
        entry = self.target_mount()
        if entry:
            if not self.owned_mount(entry) or self.remote_hash(STOCK) != PATCHED_SHA:
                raise UnsafeStateError("Unknown target mount; it was not changed or unmounted.")
            # Starting the normal init service is also attempted if stop/unmount fails.
            try:
                self.shell("stop", SERVICE)
                self.shell("umount", STOCK)
            finally:
                self.shell("start", SERVICE)
        else:
            if self.remote_hash(STOCK) != STOCK_SHA:
                raise UnsafeStateError("Unbound target path is not the approved stock binary.")
            self.shell("start", SERVICE)
        time.sleep(2)
        if self.target_mount() is not None:
            raise ValueError("Target remains mounted after recovery.")
        runtime = self.verify_target(STOCK_SHA)
        self.state.update({"active": False, "phase": "restored", "recovery_succeeded": True,
                           "stock_runtime": runtime})
        save(self.state)

    def start(self, *, original_adb_root=None):
        verify_assets()
        old = read_state()
        if CAMPUS_LOCK.exists():
            raise BusyError("Campus replay is running; stop it before this diagnostic.")
        if old:
            self.validate_state(old)
        elif STATE.exists():
            raise UnsafeStateError("Existing experiment state has no recognized owner.")
        if old.get("active"):
            raise UnsafeStateError("An active experiment state already exists; inspect or restore it first.")
        if self.target_mount() is not None:
            raise UnsafeStateError("Target is already mounted; no changes were made.")
        original_root = self.shell("getprop", "service.adb.root").strip() if original_adb_root is None else original_adb_root
        if original_adb_root is None and old:
            original_root = self.restoration_target(old, original_root)
        if original_root not in ("", "0", "1"):
            raise ValueError("Unexpected original adbd root property.")
        candidates = [entry for entry in self.mounts() if REMOTE == entry["point"] or REMOTE.startswith(entry["point"].rstrip("/") + "/")]
        if not candidates:
            raise ValueError("Could not identify the temporary file filesystem.")
        filesystem = max(candidates, key=lambda entry: len(entry["point"]))
        relative = REMOTE[len(filesystem["point"].rstrip("/")):].lstrip("/")
        binding = {"root": posixpath.normpath(posixpath.join(filesystem["root"], relative)),
                   "source": filesystem["source"], "fstype": filesystem["fstype"]}
        self.state = {"owner": OWNER, "serial": SERIAL, "avd": AVD, "stock_path": STOCK,
                      "temporary_path": REMOTE, "original_sha256": STOCK_SHA, "patched_sha256": PATCHED_SHA,
                      "original_adb_root": original_root, "active": False, "phase": "preparing",
                      "binding": binding, "mount_id": None, "adbd_restored": False,
                      "history": state_history(old),
                      "limitation": "Temporary valid-GGA diagnostic only; invalid fixes are not covered."}
        save(self.state)
        try:
            self.root()
            if self.target_mount() is not None or CAMPUS_LOCK.exists():
                raise ValueError("Target mount or campus replay changed during preparation.")
            if self.remote_hash(STOCK) != STOCK_SHA:
                raise ValueError("Stock hash changed during preparation.")
            self.runtime(STOCK_SHA)
            self.call("push", str(PATCHED), REMOTE, timeout=30)
            self.shell("chmod", "755", REMOTE)
            self.call("push", str(MOUNT_PROBE), REMOTE_MOUNT_PROBE, timeout=30)
            self.shell("chmod", "755", REMOTE_MOUNT_PROBE)
            if self.remote_hash(REMOTE_MOUNT_PROBE) != MOUNT_PROBE_SHA:
                raise ValueError("Pushed mount probe hash mismatch.")
            label_parts = self.shell("ls", "-Zd", STOCK).split()
            label = label_parts[0] if label_parts else ""
            if not re.fullmatch(r"[A-Za-z0-9_]+:[A-Za-z0-9_]+:[A-Za-z0-9_]+:s[0-9]+", label):
                raise ValueError("Unexpected stock SELinux label; no policy changes were made.")
            self.shell("chcon", label, REMOTE)
            if self.remote_hash(REMOTE) != PATCHED_SHA:
                raise ValueError("Pushed temporary binary hash mismatch.")
            self.state.update({"mount_attempted": True, "active": True, "phase": "mounting",
                               "temporary_selinux_label": label})
            save(self.state)
            self.shell("mount", "--bind", REMOTE, STOCK)
            entry = self.target_mount()
            if not self.owned_mount(entry):
                raise ValueError("Could not confirm ownership of the new bind mount.")
            self.state["mount_id"] = entry["id"]
            save(self.state)
            # A file bound from /data inherits nosuid, which prevents init's
            # ordinary SELinux domain transition. Match the vendor executable
            # on this one owned file mount; keep the test binary read-only.
            self.shell(REMOTE_MOUNT_PROBE)
            entry = self.target_mount()
            if not self.owned_mount(entry) or "nosuid" in entry["options"] or "ro" not in entry["options"]:
                raise ValueError("The temporary executable mount flags were not applied.")
            source_mount = next((m for m in self.mounts() if m["point"] == filesystem["point"]), None)
            if source_mount is None or set(source_mount["options"]) != set(filesystem["options"]):
                raise ValueError("Source filesystem flags changed unexpectedly.")
            self.state["source_filesystem_options_verified"] = source_mount["options"]
            self.state["temporary_mount_options"] = entry["options"]
            save(self.state)
            try:
                self.shell("stop", SERVICE)
            finally:
                self.shell("start", SERVICE)
            time.sleep(2)
            runtime = self.verify_target(PATCHED_SHA)
            self.state.update({"phase": "active", "experimental_runtime": runtime})
            save(self.state)
        except BaseException as exc:
            self.state["error"] = f"{type(exc).__name__}: {exc}"
            try:
                self.recover_stock()
            except BaseException as recovery_error:
                self.state.update({"phase": "recovery_required", "recovery_succeeded": False,
                                   "recovery_error": f"{type(recovery_error).__name__}: {recovery_error}"})
                save(self.state)
            raise

    def validate_state(self, state):
        fixed = {"owner": OWNER, "serial": SERIAL, "avd": AVD, "stock_path": STOCK,
                 "temporary_path": REMOTE, "original_sha256": STOCK_SHA, "patched_sha256": PATCHED_SHA}
        if (not isinstance(state, dict) or any(state.get(key) != value for key, value in fixed.items())
                or state.get("original_adb_root") not in ("", "0", "1")
                or ("pending_adb_root_restore" in state and state["pending_adb_root_restore"] not in ("", "0", "1"))
                or type(state.get("active")) is not bool
                or type(state.get("adbd_restored")) is not bool
                or state.get("phase") not in {"preparing", "mounting", "active", "recovery_required", "restored", "expired"}):
            raise UnsafeStateError("State does not belong to this fixed experiment; refusing restore.")
        binding = state.get("binding")
        if (not isinstance(binding, dict) or set(binding) != {"root", "source", "fstype"}
                or not all(isinstance(binding[key], str) and binding[key] for key in binding)
                or not binding["root"].startswith("/")
                or posixpath.normpath(binding["root"]) != binding["root"]
                or not binding["root"].endswith("/" + posixpath.basename(REMOTE))
                or state.get("mount_id") is not None and not re.fullmatch(r"[1-9][0-9]*", str(state["mount_id"]))):
            raise UnsafeStateError("Recorded bind ownership is invalid; refusing recovery.")

    def restore(self):
        if CAMPUS_LOCK.exists():
            raise BusyError("Campus replay is running; restore will not change the device.")
        state = read_state()
        self.validate_state(state)
        self.state = state
        entry = self.target_mount()
        if entry and not self.owned_mount(entry):
            raise UnsafeStateError("Owned patched mount is not present; no mount was changed.")
        entered = self.shell("getprop", "service.adb.root").strip()
        if entered not in ("", "0", "1"):
            raise UnsafeStateError("Unexpected entering adbd root property.")
        self.adb_root_to_restore = self.restoration_target(state, entered)
        try:
            self.root()
            self.recover_stock()
        except BaseException as exc:
            self.state.update({"phase": "recovery_required", "recovery_succeeded": False,
                               "recovery_error": f"{type(exc).__name__}: {exc}"})
            save(self.state)
            raise

    def ensure(self):
        if CAMPUS_LOCK.exists():
            raise BusyError("Campus replay is running; ensure will not change or elevate the device.")
        verify_assets()
        state = read_state()
        if not state:
            if STATE.exists():
                raise UnsafeStateError("Existing experiment state has no recognized owner.")
            self.start()
            return
        self.validate_state(state)
        self.state = state
        entry = self.target_mount()
        partial = state["phase"] in {"preparing", "mounting", "recovery_required"}
        if entry and (not self.owned_mount(entry)
                      or not (state["active"] or partial and state.get("mount_attempted"))):
            raise UnsafeStateError("Existing target mount is not this active experiment; no changes were made.")
        # Shell UID2000 may lack read access to this executable. Ownership
        # is checked above without elevation; complete_owned_mount verifies the
        # binary after the stable root transition, before any mount/service edit.
        entered_root = self.shell("getprop", "service.adb.root").strip()
        if entered_root not in ("", "0", "1"):
            raise ValueError("Unexpected entering adbd root property.")
        self.adb_root_to_restore = self.restoration_target(state, entered_root)
        if CAMPUS_LOCK.exists():
            raise BusyError("Campus replay started before ensure verification.")
        self.root()
        if CAMPUS_LOCK.exists():
            raise BusyError("Campus replay started during ensure verification.")
        entry = self.target_mount()
        if entry:
            if not self.owned_mount(entry) or not (state["active"] or partial and state.get("mount_attempted")):
                raise UnsafeStateError("Target mount changed during ensure; it was not modified.")
            self.complete_owned_mount(entry, partial=partial)
            return
        runtime = self.verify_target(STOCK_SHA)
        if self.target_mount() is not None:
            raise UnsafeStateError("Target mount appeared during stock verification; refusing restart.")
        if state.get("active") or partial:
            self.state = {**state, "history": state_history(state), "active": False,
                          "phase": "expired", "expired_stock_runtime": runtime,
                          "expiration_reason": "Owned temporary mount is gone; original path and running executable verified."}
            save(self.state)
        self.start(original_adb_root=self.adb_root_to_restore)
        self.state["ensure_action"] = "started_from_verified_stock"
        save(self.state)

    def status(self):
        state = read_state()
        result = {"serial": SERIAL, "avd": AVD, "recorded_active": bool(state.get("active")),
                  "recorded_phase": state.get("phase")}
        try:
            result["target_mounted"] = self.target_mount() is not None
            result["target_sha256"] = self.remote_hash(STOCK)
        except (ValueError, RuntimeError) as exc:
            log_detail("status target probe", exc)
            result["target_probe_error"] = "定位路径检查失败，详见本机日志。"
        try:
            result["runtime"] = self.runtime()
        except (ValueError, RuntimeError) as exc:
            log_detail("status runtime probe", exc)
            result["runtime_probe_error"] = "定位服务检查失败，详见本机日志。"
        return result


def outcome(experiment, error, operation):
    state = experiment.state or {}
    if error is None:
        code, message, retryable = "ok", "定位兼容检查完成。", False
    elif isinstance(error, WrongDeviceError):
        code, message, retryable = "wrong_device", "连接的模拟器与本台配置不符，已停止处理。", False
    elif isinstance(error, BusyError):
        code, message, retryable = "busy", "本台仍有运行任务或定位操作，请等待结束后重试。", False
    elif isinstance(error, UnsafeStateError):
        code, message, retryable = "unsafe_state", "定位挂载或记录与本工具不一致，已停止自动处理。", False
    elif isinstance(error, TransportUnavailable) or transport_error(error):
        code, message, retryable = "transport_unavailable", "模拟器连接暂时中断；请保持模拟器开启后重试。", True
    elif isinstance(error, KeyboardInterrupt):
        code, message, retryable = "interrupted", "定位检查已取消，请检查模拟器当前状态。", False
    else:
        code, message, retryable = "verification_failed", "定位兼容检查未通过，详细原因已保存到本机日志。", False
    return {"ok": error is None, "code": code, "message": message,
            "action": state.get("ensure_action", operation), "retryable": retryable,
            "active": bool(state.get("active")), "phase": state.get("phase"),
            "adbd_restored": state.get("adbd_restored")}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--start", action="store_true")
    operation.add_argument("--restore", action="store_true")
    operation.add_argument("--ensure", action="store_true")
    parser.add_argument("--adb", default=shutil.which("adb") or str(Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "platform-tools" / "adb.exe"))
    args = parser.parse_args(argv)
    experiment = Experiment(args.adb)
    descriptor = None
    result = 0
    failure = None
    operation_name = "ensure" if args.ensure else "start" if args.start else "restore"
    try:
        experiment.wait_stable()
        if not args.start and not args.restore and not args.ensure:
            print(json.dumps(experiment.status(), indent=2))
            return 0
        if args.ensure and CAMPUS_LOCK.exists():
            raise BusyError("Campus replay is running; ensure will not change or elevate the device.")
        CACHE.mkdir(parents=True, exist_ok=True)
        try:
            descriptor = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise BusyError("Another experiment controller or an unreviewed lock exists.") from exc
        os.write(descriptor, str(os.getpid()).encode("ascii"))
        if args.ensure:
            experiment.ensure()
        elif args.start:
            experiment.start()
        else:
            experiment.restore()
    except (OSError, ValueError, RuntimeError, KeyboardInterrupt) as exc:
        failure = exc
        log_detail("operation failed", exc)
        result = 130 if isinstance(exc, KeyboardInterrupt) else 1
    finally:
        try:
            experiment.restore_adbd()
        except BaseException as exc:
            if experiment.state is not None:
                experiment.state.update({"adbd_restored": False, "adbd_restore_error": f"{type(exc).__name__}: {exc}"})
                try:
                    save(experiment.state)
                except OSError as state_error:
                    log_detail("could not record adbd restore failure", state_error)
            log_detail("adbd restore failed", exc)
            failure = exc
            result = result or 1
        if descriptor is not None:
            os.close(descriptor)
            try:
                if LOCK.read_bytes() != str(os.getpid()).encode("ascii"):
                    raise UnsafeStateError("Controller lock ownership changed; the lock was preserved.")
                LOCK.unlink()
            except (OSError, UnsafeStateError) as lock_error:
                failure = lock_error
                log_detail("lock release failed", lock_error)
                result = result or 1
    if args.start or args.restore or args.ensure:
        summary = outcome(experiment, failure, operation_name)
        if failure is not None:
            print(summary["message"], file=sys.stderr)
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    return result


if __name__ == "__main__":
    raise SystemExit(main())
