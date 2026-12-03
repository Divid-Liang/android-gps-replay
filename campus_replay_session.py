"""Track one local emulator replay; never operates application submission UI."""
import argparse
import csv
import datetime
import json
import math
import os
from pathlib import Path
import queue
import re
import stat
import subprocess
import sys
import tempfile
import threading
import uuid

import gps_replay
import run_settings
from manager_tasks import process_identity


BASE = Path(__file__).resolve().parent
STATE = BASE / "campus-replay-state.json"
STOP = BASE / "stop-campus-replay.flag"
LOCK = BASE / "campus-replay.lock"
LOG = BASE / "setup-cache" / "campus-replay.log"
SERIAL = "emulator-5560"


def save(state):
    temporary = STATE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(STATE)


def _read_stdout(stream, events):
    try:
        for line in stream:
            events.put(("line", line))
    except Exception as exc:
        events.put(("error", str(exc)))
    finally:
        events.put(("eof", None))


def _terminate_child(process):
    if process is None:
        return None
    if process.poll() is None:
        process.terminate()
    try:
        return process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        return process.wait(timeout=5)


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _same_number(value, expected):
    return _finite(value) and _finite(expected) and math.isclose(value, expected, rel_tol=1e-9, abs_tol=1e-6)


def _load_resume_state(plan, route):
    """Read a stopped controller checkpoint; never infer an application result."""
    info = STATE.lstat()
    if (not stat.S_ISREG(info.st_mode) or STATE.is_symlink()
            or getattr(info, "st_file_attributes", 0) & 0x400
            or not 0 < info.st_size <= 65536):
        raise ValueError("Previous replay state is not a regular local checkpoint.")
    raw = STATE.read_bytes()
    if len(raw) > 65536:
        raise ValueError("Previous replay state is too large.")
    saved = json.loads(raw.decode("utf-8"))
    if not isinstance(saved, dict):
        raise ValueError("Previous replay state is invalid.")
    if (saved.get("state") != "stopped" or saved.get("serial") != SERIAL
            or saved.get("plan_path") != plan["plan_path"]
            or saved.get("route_snapshot") != plan["route_path"]
            or saved.get("child_process_exited") is not True
            or saved.get("gps_zero_speed_command_succeeded") is not True
            or type(saved.get("controller_return_code")) is not int
            or saved["controller_return_code"] != 0):
        raise ValueError("Previous replay is not a confirmed stopped session for this plan.")
    for key, expected in (("requested_distance_m", plan["target_distance_m"]),
                          ("pace_seconds_per_km", plan["pace_seconds_per_km"]),
                          ("speed_mps", plan["speed_mps"]),
                          ("target_duration_seconds", plan["target_duration_seconds"]),
                          ("replay_duration_seconds", route[-1].elapsed_seconds)):
        if not _same_number(saved.get(key), expected):
            raise ValueError("Previous replay parameters do not match the immutable plan.")
    if ("route_snapshot_sha256" in saved
            and saved["route_snapshot_sha256"] != plan["route_snapshot_sha256"]):
        raise ValueError("Previous replay route digest does not match the plan.")
    elapsed = saved.get("elapsed_seconds")
    if (not _finite(elapsed) or not 0 < elapsed < route[-1].elapsed_seconds
            or not _same_number(saved.get("expected_path_distance_m"), elapsed * plan["speed_mps"])):
        raise ValueError("Previous replay offset is invalid or already finished.")
    # Retain a stable read before authorizing continuation. load_plan already
    # validates the source, immutable route hash, distance and instance paths.
    if STATE.read_bytes() != raw:
        raise ValueError("Previous replay state changed while being checked.")
    return saved


def _checkpoint_identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _interrupted_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Interrupted checkpoint contains duplicate fields.")
        result[key] = value
    return result


def _read_interrupted_state():
    if STATE != BASE / "campus-replay-state.json" or BASE.resolve() != BASE.absolute():
        raise ValueError("Interrupted checkpoint does not belong to this instance.")
    info = STATE.lstat()
    if (not stat.S_ISREG(info.st_mode) or STATE.is_symlink()
            or getattr(info, "st_file_attributes", 0) & 0x400
            or not 0 < info.st_size <= 65536):
        raise ValueError("Interrupted checkpoint is not a regular local file.")
    descriptor = os.open(STATE, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if _checkpoint_identity(opened) != _checkpoint_identity(info):
            raise ValueError("Interrupted checkpoint changed while opening.")
        raw = stream.read(65537)
        if _checkpoint_identity(os.fstat(stream.fileno())) != _checkpoint_identity(info):
            raise ValueError("Interrupted checkpoint changed while reading.")
    if len(raw) > 65536 or _checkpoint_identity(STATE.lstat()) != _checkpoint_identity(info):
        raise ValueError("Interrupted checkpoint changed while reading.")
    saved = json.loads(raw.decode("utf-8"), object_pairs_hook=_interrupted_object)
    if not isinstance(saved, dict):
        raise ValueError("Interrupted checkpoint has an invalid structure.")
    return saved, raw, _checkpoint_identity(info)


def _validate_interrupted(saved, plan, route, *, require_zero):
    checked = run_settings.load_plan(BASE, plan["plan_path"])
    if checked != plan or gps_replay.load_route(checked["route_path"]) != route:
        raise ValueError("Interrupted checkpoint requires the original immutable plan and route.")
    if (not isinstance(saved.get("state"), str) or saved["state"] not in {"failed", "interrupted", "stopped"}
            or saved.get("serial") != SERIAL or saved.get("plan_path") != plan["plan_path"]
            or saved.get("route_snapshot") != plan["route_path"]
            or saved.get("route_snapshot_sha256") != plan["route_snapshot_sha256"]
            or saved.get("child_process_exited") is not True
            or type(saved.get("gps_zero_speed_command_succeeded")) is not bool
            or saved.get("application_distance_verified") is not False
            or saved.get("platform_submission_verified") is not False
            or (require_zero and saved.get("gps_zero_speed_command_succeeded") is not True)):
        raise ValueError("Interrupted checkpoint is not eligible for continuation.")
    for key, expected in (("requested_distance_m", plan["target_distance_m"]),
                          ("pace_seconds_per_km", plan["pace_seconds_per_km"]),
                          ("speed_mps", plan["speed_mps"]),
                          ("target_duration_seconds", plan["target_duration_seconds"]),
                          ("replay_duration_seconds", route[-1].elapsed_seconds)):
        if not _same_number(saved.get(key), expected):
            raise ValueError("Interrupted checkpoint parameters do not match the original plan.")
    elapsed = saved.get("elapsed_seconds")
    if (not _finite(elapsed) or not 0 < elapsed < route[-1].elapsed_seconds
            or not _same_number(saved.get("expected_path_distance_m"), elapsed * plan["speed_mps"])):
        raise ValueError("Interrupted checkpoint offset is invalid or already finished.")
    for name in ("controller_pid", "child_pid"):
        if name == "child_pid" and name not in saved:
            continue
        pid = saved.get(name)
        if (type(pid) is not int or not 0 < pid <= 0xffffffff
                or process_identity(pid).get("state") != "exited"):
            raise ValueError("Interrupted replay process has not been confirmed exited.")


def inspect_interrupted_checkpoint(plan, route, *, require_zero=True):
    """Read-only eligibility check; it does not repair, restart or contact GPS."""
    if type(require_zero) is not bool or LOCK.exists():
        raise ValueError("A replay lock or invalid inspection mode prevents continuation.")
    saved, raw, identity = _read_interrupted_state()
    _validate_interrupted(saved, plan, route, require_zero=require_zero)
    current, current_raw, current_identity = _read_interrupted_state()
    if current_raw != raw or current_identity != identity or current != saved or LOCK.exists():
        raise ValueError("Interrupted checkpoint changed while being checked.")
    return saved


def _interrupted_owner():
    owner = BASE / "oneclick-run.lock"
    info = owner.lstat()
    if (not stat.S_ISREG(info.st_mode) or owner.is_symlink()
            or getattr(info, "st_file_attributes", 0) & 0x400
            or not 0 < info.st_size <= 16 or owner.read_bytes() != str(os.getpid()).encode("ascii")):
        raise ValueError("Only the owning live runner may prepare interrupted continuation.")


def _interrupted_archive(raw):
    cache = BASE / "setup-cache"
    parent = cache / "interrupted-checkpoints"
    for path in (cache, parent):
        path.mkdir(exist_ok=True)
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode) or path.is_symlink()
                or getattr(info, "st_file_attributes", 0) & 0x400 or path.resolve() != path.absolute()):
            raise ValueError("Interrupted checkpoint archive path is redirected.")
    archive = parent / ("interruption-" + uuid.uuid4().hex)
    archive.mkdir()
    with (archive / "campus-replay-state.json").open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    return archive


def prepare_interrupted_resume(plan, route, *, zero_speed_confirmed=False, zero_speed_action=None):
    """Archive an exited replay failure and authorize its exact saved offset.

    zero_speed_confirmed is an explicit caller assertion that it just sent a
    successful zero-speed command to the already verified device/checkpoint.
    Alternatively, zero_speed_action is called once under the replay lock
    when the checkpoint lacks zero-speed confirmation. The caller supplies
    its already verified-device action; this helper imports no device client.
    """
    if type(zero_speed_confirmed) is not bool:
        raise ValueError("Interrupted zero-speed confirmation must be explicit.")
    if zero_speed_action is not None and (not callable(zero_speed_action) or zero_speed_confirmed):
        raise ValueError("Interrupted zero-speed action must be callable and mutually exclusive with confirmation.")
    may_confirm_zero = zero_speed_confirmed or zero_speed_action is not None
    _interrupted_owner()
    inspect_interrupted_checkpoint(plan, route, require_zero=not may_confirm_zero)
    saved, raw, identity = _read_interrupted_state()
    descriptor = None
    lock_identity = None
    temporary = None
    try:
        descriptor = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.write(descriptor, str(os.getpid()).encode("ascii"))
        lock_identity = _checkpoint_identity(os.fstat(descriptor))
        locked_saved, locked_raw, locked_identity = _read_interrupted_state()
        if locked_raw != raw or locked_identity != identity or locked_saved != saved:
            raise ValueError("Interrupted checkpoint changed before the recovery lock was acquired.")
        _validate_interrupted(saved, plan, route, require_zero=not may_confirm_zero)
        archive = _interrupted_archive(raw)
        if zero_speed_action is not None and saved["gps_zero_speed_command_succeeded"] is not True:
            zero_speed_action()
            zero_speed_confirmed = True
        prepared = dict(saved)
        prepared.update(state="stopped", controller_return_code=0,
                        recovery_origin_state=saved["state"],
                        recovery_original_controller_return_code=saved.get("controller_return_code"),
                        recovery_prepared=True,
                        recovery_prepared_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        recovery_source_archive=str(archive / "campus-replay-state.json"))
        if zero_speed_confirmed:
            prepared.update(gps_zero_speed_command_succeeded=True, recovery_zero_confirmed=True)
        temporary = STATE.with_name(".interrupted-resume-" + uuid.uuid4().hex + ".tmp")
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(prepared, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        _interrupted_owner()
        current, current_raw, current_identity = _read_interrupted_state()
        if current_raw != raw or current_identity != identity or current != saved:
            raise ValueError("Interrupted checkpoint changed before continuation was prepared.")
        _validate_interrupted(current, plan, route, require_zero=not zero_speed_confirmed)
        os.replace(temporary, STATE)
        temporary = None
        return _load_resume_state(plan, route)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        if descriptor is not None:
            os.close(descriptor)
            try:
                if (_checkpoint_identity(LOCK.lstat()) == lock_identity
                        and LOCK.read_bytes() == str(os.getpid()).encode("ascii")):
                    LOCK.unlink()
            except OSError:
                pass


def _remaining_route(route, offset):
    if not _finite(offset) or not 0 < offset < route[-1].elapsed_seconds:
        raise ValueError("Replay resume offset is outside the route.")
    start = gps_replay.interpolate(route, offset)
    return [gps_replay.Point(0.0, start.latitude, start.longitude, start.altitude_m)] + [
        gps_replay.Point(point.elapsed_seconds - offset, point.latitude, point.longitude, point.altitude_m)
        for point in route if point.elapsed_seconds > offset]


def _write_remaining_route(route, plan):
    # Keep the new file local and exclusive; never replace the frozen route.
    cache = BASE / "setup-cache"
    cache.mkdir(exist_ok=True)
    if cache.resolve() != cache.absolute():
        raise ValueError("Replay cache path is redirected.")
    descriptor, filename = tempfile.mkstemp(prefix="replay-resume-", suffix=".csv", dir=cache)
    path = Path(filename)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, lineterminator="\n")
            writer.writerow(("elapsed_seconds", "latitude", "longitude", "altitude_m"))
            writer.writerows((repr(p.elapsed_seconds), repr(p.latitude), repr(p.longitude), repr(p.altitude_m))
                             for p in route)
        loaded = gps_replay.load_route(path)
        if loaded != route:
            raise ValueError("Resume route serialization changed its coordinates.")
        return path
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _run_session(route, plan, *, resume_state=None):
    speed = plan["speed_mps"]
    offset = 0.0 if resume_state is None else resume_state["elapsed_seconds"]
    resumed = _remaining_route(route, offset) if resume_state is not None else None
    replay_route_path = plan["route_path"]
    remaining_path = None
    if resumed is not None:
        remaining_path = _write_remaining_route(resumed, plan)
        replay_route_path = str(remaining_path)
    state = {
        "state": "starting", "controller_pid": os.getpid(), "serial": SERIAL,
        "requested_distance_m": plan["target_distance_m"], "pace_seconds_per_km": plan["pace_seconds_per_km"],
        "speed_mps": speed, "target_duration_seconds": plan["target_duration_seconds"],
        "plan_path": plan["plan_path"], "route_snapshot": plan["route_path"],
        "replay_duration_seconds": route[-1].elapsed_seconds,
        "elapsed_seconds": offset, "expected_path_distance_m": offset * speed,
        "started_at": datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).isoformat(),
        "application_distance_verified": False, "platform_submission_verified": False,
        "gps_zero_speed_attempted": False, "gps_zero_speed_command_succeeded": False,
    }
    if "route_snapshot_sha256" in plan:
        state["route_snapshot_sha256"] = plan["route_snapshot_sha256"]
    if resume_state is not None:
        state.update(started_at=resume_state.get("started_at", state["started_at"]),
                     resumed_at=state["started_at"], resume_offset_seconds=offset)
    # Save before launching so a failed launch also requires an intentional retry.
    save(state)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    command = [sys.executable, "-u", str(BASE / "gps_replay.py"), replay_route_path,
               "--play", "--device", SERIAL, "--speed-mps", str(speed), "--satellites", "8"]
    process = None
    reader = None
    return_code = None
    controller_return_code = 1
    stopped = False
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("w", encoding="utf-8") as log:
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       encoding="utf-8", errors="replace", env=env,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            state.update({"child_pid": process.pid, "state": "running"})
            save(state)
            print("Local GPS replay started; application scoring is not yet verified.", flush=True)
            events = queue.Queue()
            reader = threading.Thread(target=_read_stdout, args=(process.stdout, events), daemon=True)
            reader.start()
            next_progress = offset
            stdout_finished = False
            while True:
                # Stop requests are checked even when the stdout reader is blocked.
                if STOP.exists():
                    stopped = True
                    break
                try:
                    event, value = events.get(timeout=0.2)
                except queue.Empty:
                    event, value = None, None
                if event == "line":
                    log.write(value)
                    log.flush()
                    match = re.match(r"\s*([0-9]+(?:\.[0-9]+)?)\s+秒", value)
                    if match:
                        relative = float(match.group(1))
                        elapsed = offset + relative
                        if (not _finite(relative) or relative < 0
                                or elapsed + .011 < state["elapsed_seconds"]
                                or elapsed > route[-1].elapsed_seconds + .011):
                            raise RuntimeError("Replay progress is outside the current route segment.")
                        elapsed = min(route[-1].elapsed_seconds, max(state["elapsed_seconds"], elapsed))
                        state.update({"elapsed_seconds": elapsed, "expected_path_distance_m": elapsed * speed})
                        save(state)
                        if elapsed >= next_progress:
                            print(f"GPS replay {elapsed:.0f}s; nominal path {elapsed * speed:.0f}m", flush=True)
                            next_progress = elapsed + 30
                elif event == "error":
                    raise RuntimeError("Could not read replay output: " + value)
                elif event == "eof":
                    stdout_finished = True
                child_return_code = process.poll()
                if child_return_code is not None and stdout_finished and events.empty():
                    return_code = child_return_code
                    break
            state["state"] = "stopped" if stopped else ("completed" if return_code == 0 else "failed")
            controller_return_code = 0 if stopped else (return_code if return_code is not None else 1)
    except BaseException as exc:
        state.update({"state": "interrupted", "controller_error": f"{type(exc).__name__}: {exc}"})
        controller_return_code = 130 if isinstance(exc, KeyboardInterrupt) else 1
        print("Replay interrupted: " + state["controller_error"], flush=True)
    finally:
        cleanup_errors = []
        try:
            return_code = _terminate_child(process)
            state["child_process_exited"] = process is None or process.poll() is not None
        except BaseException as exc:
            state["child_process_exited"] = False
            cleanup_errors.append(f"Could not terminate replay child: {type(exc).__name__}: {exc}")
        if reader is not None:
            reader.join(timeout=0.5)
        state["gps_zero_speed_attempted"] = True
        try:
            last = gps_replay.interpolate(route, state["elapsed_seconds"])
            gps_replay.run_adb(gps_replay.geo_command("adb", SERIAL, last, speed_mps=0.0, satellites=8))
            state["gps_zero_speed_command_succeeded"] = True
        except BaseException as exc:
            message = f"Could not set stopped GPS speed: {type(exc).__name__}: {exc}"
            state["gps_zero_speed_error"] = message
            cleanup_errors.append(message)
        if cleanup_errors:
            state["state_before_cleanup_failure"] = state["state"]
            state["state"] = "failed"
            state["cleanup_errors"] = cleanup_errors
            controller_return_code = controller_return_code or 1
            for message in cleanup_errors:
                print(message, flush=True)
        state.update({
            "return_code": return_code, "controller_return_code": controller_return_code,
            "finished_at": datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).isoformat(),
        })
        try:
            save(state)
        except (OSError, ValueError) as exc:
            print(f"Could not save final replay state: {exc}", flush=True)
            controller_return_code = controller_return_code or 1
        if remaining_path is not None and state.get("child_process_exited") is True:
            try:
                remaining_path.unlink(missing_ok=True)
            except OSError:
                pass
    print("Replay state: " + state["state"], flush=True)
    return controller_return_code


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--new-session", action="store_true", help="Intentionally replace previous session state; never bypasses an active lock or stop marker.")
    modes.add_argument("--resume-session", action="store_true", help="Continue only a confirmed stopped checkpoint with the same explicit immutable plan.")
    parser.add_argument("--plan", type=Path, help="Reuse the validated, immutable plan created by the one-click entry.")
    args = parser.parse_args(argv)
    lock_descriptor = None
    result = 1
    try:
        # O_EXCL makes acquisition atomic, including simultaneous launches.
        try:
            lock_descriptor = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise RuntimeError("A session lock exists; inspect the running or previous controller before restarting.") from exc
        os.write(lock_descriptor, str(os.getpid()).encode("ascii"))
        if args.resume_session and args.plan is None:
            raise ValueError("Resuming requires the original explicit --plan.")
        if STATE.exists() and not (args.new_session or args.resume_session):
            raise RuntimeError("A previous session state exists; inspect it and use --new-session only for an intentional new replay.")
        if STOP.exists():
            raise RuntimeError("A stop marker exists; inspect the previous session and clear the marker before starting.")
        plan = run_settings.load_plan(BASE, args.plan) if args.plan else run_settings.build_plan(BASE)
        route = gps_replay.load_route(plan["route_path"])
        if args.resume_session:
            previous = _load_resume_state(plan, route)
            result = _run_session(route, plan, resume_state=previous)
        else:
            result = _run_session(route, plan)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Replay not started: {exc}", file=sys.stderr, flush=True)
    finally:
        if lock_descriptor is not None:
            try:
                os.close(lock_descriptor)
                LOCK.unlink()
            except OSError as exc:
                print(f"Could not release session lock: {exc}", file=sys.stderr, flush=True)
                result = result or 1
    return result


if __name__ == "__main__":
    raise SystemExit(main())
