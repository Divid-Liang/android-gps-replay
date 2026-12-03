"""Provision clean, isolated AVD configurations entirely offline.

No emulator, ADB, installer, or network client is invoked. New instances join
the local shared account library only when it is already enabled; existing
instance data and account selections are preserved.
"""
from __future__ import annotations

import argparse
import ast
import copy
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import sys
import uuid


BASE = Path(__file__).resolve().parent
OWNER = "android-gps-replay-instance"
ROOT_AVD = "Codex_GPS_Test_API35"
ROOT_SERIAL = "emulator-5560"
MAX_INSTANCES = 20
# Retained for callers and older test fixtures; registry/CLI operations use the
# dynamic helpers below rather than assuming these are the only extra devices.
SPECS = (("02", "Codex_GPS_Account02_API35", 5562),
         ("03", "Codex_GPS_Account03_API35", 5564))
SCRIPTS = (
    "start_environment.py", "start_environment.cmd", "start.cmd", "gps_panel.py",
    "gps_replay.py", "oneclick_run.py", "oneclick_run.cmd", "oneclick_ui.py",
    "stop_oneclick_run.cmd", "campus_replay_session.py", "gnss_service_experiment.py",
    "run_settings.py", "emulator_console.py", "credential_store.py", "login_helper.py",
    "android_connection.py", "app_compat.py", "ui_sampling.py", "unicode_input.py", "shared_accounts.py", "manager_tasks.py", "task_pause.py", "campus_popups.py",
)
# Only these reviewed modules may be absent from a manifest created by an older
# release. Other required code/assets must still be present and hash-verified.
SAFE_ADDITIVE_CODE_FILES = frozenset({
    "run_settings.py", "emulator_console.py", "credential_store.py", "login_helper.py",
    "android_connection.py", "app_compat.py", "ui_sampling.py", "unicode_input.py", "shared_accounts.py", "manager_tasks.py", "task_pause.py", "campus_popups.py",
    "unicode-input/ExactText.java", "setup-cache/exact-text.dex", "setup-cache/exact-text-manifest.json",
})
ASSETS = (
    "unicode-input/ExactText.java", "setup-cache/exact-text.dex", "setup-cache/exact-text-manifest.json",
    "campus-track.csv", "campus-route.json", "campus-route-preview.svg",
    "GNSS-NOTICE.txt", "GNSS-APACHE-LICENSE.txt",
    "setup-cache/read_run_ocr.py", "setup-cache/read_run_ocr.ps1",
    "setup-cache/gnss-service.ranchu.original",
    "setup-cache/gnss-service.ranchu.validfix-test",
    "setup-cache/gnss-validfix-test-manifest.json",
    "setup-cache/remount-gnss-bind-x86_64",
    "setup-cache/remount-gnss-bind-manifest.json",
)
EXPECTED_FIXED = {
    "start_environment.py": (1, 0),
    "oneclick_run.py": (0, 2),
    "campus_replay_session.py": (0, 1),
    "gnss_service_experiment.py": (1, 1),
    "gps_panel.py": (0, 1),
}
GNSS_HASHES = {
    "setup-cache/gnss-service.ranchu.original": "08dd0d569f100d998eb22f137e08bcf7726591964785a811c0af67e5264060d5",
    "setup-cache/gnss-service.ranchu.validfix-test": "b5ee444ed1f108a9e82a9d222dcdc7714fc9c4043fdf62ba39edd2ed497d70ed",
    "setup-cache/remount-gnss-bind-x86_64": "b2cf583012b6b5fb7a1b9d52ea16c3308482c8c566616513dbcd44186fdaa2a1",
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encoded_json(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def instance_spec(number):
    if type(number) is not int or not 1 <= number <= MAX_INSTANCES:
        raise ValueError(f"模拟器总数须在1到{MAX_INSTANCES}之间。")
    instance_id = f"{number:02d}"
    avd = ROOT_AVD if number == 1 else f"Codex_GPS_Account{instance_id}_API35"
    return instance_id, avd, 5560 + (number - 1) * 2


def specs_for_total(total):
    instance_spec(total)
    return tuple(instance_spec(number) for number in range(2, total + 1))


def root_entry():
    return {"id": "01", "label": "账号01", "avd_name": ROOT_AVD,
            "serial": ROOT_SERIAL, "port": 5560, "memory_mb": 3072,
            "directory": str(BASE),
            "avd_dir": str(Path.home() / ".android" / "avd" / f"{ROOT_AVD}.avd")}


def registered_specs(registry):
    """Validate canonical identities before trusting any registry filesystem path."""
    if (not isinstance(registry, dict) or registry.get("owner") != OWNER
            or type(registry.get("schema_version")) is not int or registry["schema_version"] != 1):
        raise ValueError("实例清单不属于本工具或版本未知。")
    entries = registry.get("instances")
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_INSTANCES:
        raise ValueError("实例清单缺失或实例数量超出范围。")
    found = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("实例清单格式错误。")
        instance_id = entry.get("id")
        if (not isinstance(instance_id, str) or len(instance_id) != 2
                or not instance_id.isascii() or not instance_id.isdigit()):
            raise ValueError("实例编号须为01到20。")
        spec = instance_spec(int(instance_id))
        if spec[0] != instance_id or instance_id in found:
            raise ValueError("实例编号重复或格式错误。")
        _, avd, port = spec
        directory = BASE if instance_id == "01" else BASE / "instances" / instance_id
        avd_dir = Path.home() / ".android" / "avd" / f"{avd}.avd"
        if (entry.get("avd_name") != avd or entry.get("serial") != f"emulator-{port}"
                or type(entry.get("port")) is not int or entry["port"] != port
                or type(entry.get("memory_mb")) is not int
                or entry["memory_mb"] != (3072 if instance_id == "01" else 2048)
                or not isinstance(entry.get("directory"), str)
                or Path(entry["directory"]) != directory
                or not isinstance(entry.get("avd_dir"), str)
                or Path(entry["avd_dir"]) != avd_dir):
            raise ValueError(f"实例清单身份不匹配：{instance_id}")
        if instance_id != "01":
            digest = entry.get("provision_manifest_sha256")
            if (not isinstance(digest, str) or len(digest) != 64
                    or any(char not in "0123456789abcdef" for char in digest)):
                raise ValueError(f"实例manifest摘要格式错误：{instance_id}")
        found[instance_id] = spec
    if "01" not in found:
        raise ValueError("实例清单缺少原始01设备。")
    return tuple(found[key] for key in sorted(found) if key != "01")


def replace_exact(text, before, after, count=1):
    actual = text.count(before)
    if actual != count:
        raise ValueError(f"源代码校验失败：预期替换 {count} 处，实际 {actual} 处：{before}")
    return text.replace(before, after)


MEMORY_GUARD = '''def available_memory_mb():
    """Read Windows physical memory without launching a helper process."""
    import ctypes
    class MemoryStatus(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
            (name, ctypes.c_uint64) for name in (
                "total_physical", "available_physical", "total_page", "available_page",
                "total_virtual", "available_virtual", "available_extended")]
    status = MemoryStatus()
    status.length = ctypes.sizeof(status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise StartupError("无法读取可用内存，已停止新台启动。")
    return status.available_physical // (1024 * 1024)


'''


def generated_script(name, source, instance_id, avd, port):
    text = source.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    if name == "task_pause.py":
        # This shared protocol accepts the canonical range for all registered
        # instances; the supplied serial is bound to its live owner/ticket.
        if (text.count(ROOT_AVD), text.count(ROOT_SERIAL), text.count("5560")) != (0, 0, 1):
            raise ValueError("暂停协议的设备范围校验发生变化，拒绝部署。")
        compile(text, name, "exec")
        return text.encode("utf-8")
    if name == "shared_accounts.py":
        # These constants validate the entire canonical registry; replacing
        # them with the destination AVD would corrupt cross-instance routing.
        if (text.count(ROOT_AVD), text.count(ROOT_SERIAL), text.count("5560")) != (1, 0, 1):
            raise ValueError("共享账号库的固定身份校验发生变化，拒绝部署。")
        compile(text, name, "exec")
        return text.encode("utf-8")
    expected_avd, expected_serial = EXPECTED_FIXED.get(name, (0, 0))
    if (text.count(ROOT_AVD), text.count(ROOT_SERIAL)) != (expected_avd, expected_serial):
        raise ValueError(f"源脚本固定设备字符串数量变化，拒绝生成：{name}")
    if expected_avd:
        text = replace_exact(text, ROOT_AVD, avd, expected_avd)
    if expected_serial:
        text = replace_exact(text, ROOT_SERIAL, f"emulator-{port}", expected_serial)
    if name == "start_environment.py":
        text = replace_exact(text, "CONSOLE_PORT = 5560", f"CONSOLE_PORT = {port}")
        text = replace_exact(text, '"-memory", "3072", "-cores", "4"',
                             '"-memory", "2048", "-cores", "2"')
        text = replace_exact(text, "def launch_emulator(emulator, env):\n",
                             MEMORY_GUARD + "def launch_emulator(emulator, env):\n"
                             "    if os.name == \"nt\" and available_memory_mb() < 4096:\n"
                             "        raise StartupError(\"可用内存不足 4096MB，请先关闭另一台模拟器。\")\n")
    if name == "gps_panel.py":
        text = replace_exact(text, 'root.title("电脑 GPS 轨迹回放")',
                             f'root.title("账号{instance_id} GPS 轨迹回放")')
        for guard in ('android_connection.wait_ready(adb, EXPECTED_SERIAL, expected_avd=settings["avd_name"],',
                      'if self.device.get() != EXPECTED_SERIAL:'):
            if text.count(guard) != 1:
                raise ValueError("源面板缺少固定设备隔离检查。")
    if ROOT_AVD in text or ROOT_SERIAL in text or "5560" in text:
        raise ValueError(f"生成脚本仍引用原设备：{name}")
    if name.endswith(".py"):
        compile(text, name, "exec")
    if name.lower().endswith(".cmd"):
        text = text.replace("\n", "\r\n")
    return text.encode("utf-8")


def avd_config(avd):
    return {
        "avd.ini.encoding": "UTF-8", "AvdId": avd,
        "avd.ini.displayname": avd, "abi.type": "x86_64", "hw.cpu.arch": "x86_64",
        "hw.cpu.ncore": "2", "hw.ramSize": "2048", "hw.gps": "yes", "hw.keyboard": "yes",
        "hw.gpu.enabled": "yes", "hw.gpu.mode": "auto", "hw.lcd.width": "720",
        "hw.lcd.height": "1280", "hw.lcd.density": "320", "hw.lcd.depth": "32",
        "hw.initialOrientation": "portrait", "hw.mainKeys": "no", "hw.sdCard": "no",
        "hw.audioInput": "no", "hw.audioOutput": "no", "hw.camera.back": "none",
        "hw.camera.front": "none", "hw.accelerometer": "yes", "hw.sensors.orientation": "yes",
        "hw.sensors.proximity": "yes", "disk.dataPartition.size": "4G", "tag.id": "google_apis",
        "tag.display": "Google APIs", "PlayStore.enabled": "false",
        "image.sysdir.1": "system-images/android-35/google_apis/x86_64/", "showDeviceFrame": "no",
        "skin.name": "720x1280", "skin.dynamic": "yes", "runtime.network.latency": "none",
        "runtime.network.speed": "full", "fastboot.forceColdBoot": "yes", "fastboot.forceFastBoot": "no",
    }


def read_sources():
    sources = {name: (BASE / name).read_bytes() for name in SCRIPTS + ASSETS}
    for name, expected in GNSS_HASHES.items():
        if sha(sources[name]) != expected:
            raise ValueError(f"GNSS 资产 SHA-256 不匹配：{name}")
    manifest = json.loads(sources["setup-cache/gnss-validfix-test-manifest.json"])
    if (manifest.get("original_sha256") != GNSS_HASHES["setup-cache/gnss-service.ranchu.original"]
            or manifest.get("patched_sha256") != GNSS_HASHES["setup-cache/gnss-service.ranchu.validfix-test"]):
        raise ValueError("GNSS 原件/修改件 manifest 不匹配。")
    probe_manifest = json.loads(sources["setup-cache/remount-gnss-bind-manifest.json"])
    if probe_manifest.get("sha256") != GNSS_HASHES["setup-cache/remount-gnss-bind-x86_64"]:
        raise ValueError("GNSS mount probe manifest 不匹配。")
    return sources


def identity(instance_id, avd, port):
    return {"owner": OWNER, "id": instance_id, "avd_name": avd,
            "serial": f"emulator-{port}", "codegenerated_from": str(BASE)}


def ownership_check(directory, marker, expected):
    if (directory.is_symlink() or marker.is_symlink()
            or getattr(directory, "is_junction", lambda: False)()
            or directory.resolve() != directory.absolute()):
        raise ValueError(f"不允许符号链接目标：{directory}")
    if not directory.exists():
        return False
    if not directory.is_dir() or not marker.is_file():
        raise ValueError(f"已有目录没有本工具所有权标记，拒绝覆盖：{directory}")
    value = json.loads(marker.read_text(encoding="utf-8"))
    if any(value.get(key) != entry for key, entry in expected.items()):
        raise ValueError(f"已有目录不属于本实例，拒绝覆盖：{directory}")
    return True


def build_plan(instance_id, avd, port, sdk, sources):
    if (not isinstance(instance_id, str) or not instance_id.isascii()
            or not instance_id.isdigit() or instance_spec(int(instance_id)) != (instance_id, avd, port)
            or instance_id == "01"):
        raise ValueError("新增实例身份不符合独立目录及端口规则。")
    directory = BASE / "instances" / instance_id
    avd_home = Path.home() / ".android" / "avd"
    avd_dir = avd_home / f"{avd}.avd"
    avd_ini = avd_home / f"{avd}.ini"
    who = identity(instance_id, avd, port)
    existing = ownership_check(directory, directory / "instance-owner.json", who)
    avd_existing = ownership_check(avd_dir, avd_dir / "codex-gps-setup.json", who)
    if avd_ini.exists() and not avd_existing:
        raise ValueError(f"已有 AVD 入口不属于本工具，拒绝覆盖：{avd_ini}")
    if existing != avd_existing:
        raise ValueError("实例目录与 AVD 所有权不完整，拒绝自动修补。")
    files = {}
    copied = []
    for name, data in sources.items():
        output = generated_script(name, data, instance_id, avd, port) if name in SCRIPTS else data
        if name.endswith(".py"):
            compile(output, str(directory / name), "exec")
        files[directory / name] = output
        copied.append({"path": name, "codegenerated_from": str(BASE / name),
                       "source_sha256": sha(data), "sha256": sha(output), "size": len(output)})
    files[directory / "local_setup.json"] = encoded_json({
        "sdk_root": str(sdk), "avd_name": avd, "avd_dir": str(avd_dir), "console_port": port})
    files[directory / "instance-owner.json"] = encoded_json(who)
    files[avd_dir / "codex-gps-setup.json"] = encoded_json(who)
    files[avd_dir / "config.ini"] = "".join(f"{key}={value}\n" for key, value in avd_config(avd).items()).encode("utf-8")
    files[avd_ini] = (f"avd.ini.encoding=UTF-8\npath={avd_dir}\npath.rel=avd/{avd}.avd\ntarget=android-35\n").encode("utf-8")
    files[directory / "README.md"] = (
        f"账号{instance_id}独立模拟器\n\nAVD：{avd}；设备：emulator-{port}；2048MB、2核、720×1280。\n"
        "\n此目录由根目录已验证代码生成。它是全新设备配置，没有复制任何账户、登录、成绩、历史截图或运行状态。"
        "首次启动后由用户自行登录对应账号。\n\n启动模拟器：start_environment.cmd --emulator-only。"
        "设置与检查完成后使用 oneclick_run.cmd；停止使用 stop_oneclick_run.cmd。"
        "每台的锁、状态、截图与日志只放在本目录。\n"
        "\n路线与原目录相同，来源为 OpenStreetMap 社区数据，未现场测绘；详见 campus-route.json 与预览图。"
        "GNSS 资产授权见 GNSS-NOTICE.txt 与 GNSS-APACHE-LICENSE.txt。\n"
    ).encode("utf-8")
    generated = [{"path": str(path),
                  ("initial_sha256" if path == avd_dir / "config.ini" else "sha256"): sha(data),
                  "size": len(data)}
                 for path, data in files.items() if path not in {directory / name for name in sources}]
    manifest = {**who, "schema_version": 1, "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "directory": str(directory), "avd_dir": str(avd_dir), "port": port,
                "memory_mb": 2048, "cores": 2, "screen": [720, 1280],
                "copied_files": copied, "generated_files": generated,
                "userdata_copied": False, "account_records_copied": False, "device_operations": 0}
    files[directory / "provision-manifest.json"] = encoded_json(manifest)
    return {"id": instance_id, "label": f"账号{instance_id}", "avd_name": avd,
            "serial": f"emulator-{port}", "port": port, "memory_mb": 2048,
            "directory": str(directory), "avd_dir": str(avd_dir),
            "provision_manifest_sha256": sha(files[directory / "provision-manifest.json"]),
            "existing": existing, "files": files}


def verify(plan, registered_entry=None):
    directory = Path(plan["directory"])
    manifest_path = local_owned_path(directory, "provision-manifest.json")
    manifest_bytes = manifest_path.read_bytes()
    if registered_entry is not None and sha(manifest_bytes) != registered_entry.get("provision_manifest_sha256"):
        raise ValueError(f"实例manifest与清单摘要不匹配：{plan['id']}")
    recorded = json.loads(manifest_bytes)
    who = identity(plan["id"], plan["avd_name"], plan["port"])
    if (not isinstance(recorded, dict)
            or any(recorded.get(key) != value for key, value in who.items())
            or recorded.get("schema_version") != 1
            or recorded.get("directory") != str(directory)
            or recorded.get("avd_dir") != plan["avd_dir"]
            or recorded.get("port") != plan["port"]):
        raise ValueError("实例manifest身份不匹配。")
    copies = recorded.get("copied_files")
    generated = recorded.get("generated_files")
    if (not isinstance(copies, list) or not isinstance(generated, list)
            or any(not isinstance(entry, dict) or not isinstance(entry.get("path"), str) for entry in copies + generated)
            or len({entry["path"] for entry in copies}) != len(copies)
            or {entry["path"] for entry in copies} != set(SCRIPTS + ASSETS)):
        raise ValueError("实例manifest文件白名单不完整或重复。")
    for entry in recorded["copied_files"]:
        path = local_owned_path(directory, entry["path"])
        if sha(path.read_bytes()) != entry["sha256"]:
            raise ValueError(f"实例文件校验失败：{path}")
        if path.suffix == ".py":
            compile(path.read_bytes(), str(path), "exec")
    avd_dir = Path(plan["avd_dir"])
    allowed_paths = {directory / name for name in ("local_setup.json", "instance-owner.json", "README.md")}
    allowed_paths.update({avd_dir / "config.ini", avd_dir / "codex-gps-setup.json", avd_dir.with_suffix(".ini")})
    if len(generated) != len(allowed_paths) or {Path(entry["path"]) for entry in generated} != allowed_paths:
        raise ValueError("实例生成配置清单不完整或重复。")
    for entry in recorded["generated_files"]:
        path = Path(entry["path"])
        if path not in allowed_paths or path.is_symlink() or path.resolve() != path.absolute():
            raise ValueError("实例生成配置路径超出所有权范围。")
        if path == Path(plan["avd_dir"]) / "config.ini":
            # Emulator adds runtime fields after first boot.  Its initial digest
            # remains in the manifest; verify the stable instance settings only.
            actual = dict(line.split("=", 1) for line in path.read_text(encoding="utf-8-sig").splitlines()
                          if "=" in line and not line.lstrip().startswith("#"))
            actual = {key.strip(): value.strip() for key, value in actual.items()}
            expected = avd_config(plan["avd_name"])
            keys = ("AvdId", "abi.type", "hw.cpu.ncore", "hw.ramSize", "hw.lcd.width",
                    "hw.lcd.height", "hw.gps", "image.sysdir.1", "tag.id")
            if any(actual.get(key) != expected[key] for key in keys):
                raise ValueError("AVD 的关键实例配置变化。")
            continue
        if sha(path.read_bytes()) != entry["sha256"]:
            raise ValueError(f"实例生成配置校验失败：{entry['path']}")
    config = json.loads((directory / "local_setup.json").read_text(encoding="utf-8"))
    if set(config) != {"sdk_root", "avd_name", "avd_dir", "console_port"}:
        raise ValueError("实例 local_setup.json 含非最小配置。")
    for name in SCRIPTS:
        if name in {"shared_accounts.py", "task_pause.py"}:
            generated_script(name, (directory / name).read_bytes(), plan["id"], plan["avd_name"], plan["port"])
            continue
        text = (directory / name).read_text(encoding="utf-8-sig")
        if ROOT_AVD in text or ROOT_SERIAL in text or "5560" in text:
            raise ValueError("实例脚本仍引用原设备。")
    # AST parsing never imports the scripts or runs their device-facing functions.
    for name in ("start_environment.py", "oneclick_run.py", "gnss_service_experiment.py", "campus_replay_session.py", "gps_panel.py"):
        tree = ast.parse((directory / name).read_text(encoding="utf-8"))
        constants = {node.targets[0].id: ast.literal_eval(node.value) for node in tree.body
                     if isinstance(node, ast.Assign) and len(node.targets) == 1
                     and isinstance(node.targets[0], ast.Name)
                     and node.targets[0].id in {"SERIAL", "AVD", "AVD_NAME", "CONSOLE_PORT", "EXPECTED_SERIAL"}}
        expected = {"start_environment.py": {"AVD_NAME": plan["avd_name"], "CONSOLE_PORT": plan["port"]},
                    "oneclick_run.py": {"SERIAL": plan["serial"]},
                    "gnss_service_experiment.py": {"SERIAL": plan["serial"], "AVD": plan["avd_name"]},
                    "campus_replay_session.py": {"SERIAL": plan["serial"]},
                    "gps_panel.py": {"EXPECTED_SERIAL": plan["serial"]}}[name]
        if constants != expected:
            raise ValueError(f"实例固定参数不一致：{name}")
    return len(recorded["copied_files"]) + len(recorded["generated_files"])


def local_owned_path(directory, relative):
    """Resolve a manifest member conservatively, without following links."""
    member = Path(relative)
    if member.is_absolute() or member.drive or ".." in member.parts or not member.parts:
        raise ValueError(f"不允许的实例文件路径：{relative}")
    path = directory / member
    if path.resolve() != path.absolute():
        raise ValueError(f"实例文件经过链接或目录跳转，拒绝升级：{relative}")
    try:
        path.relative_to(directory)
    except ValueError as exc:
        raise ValueError("实例文件超出对应目录。") from exc
    for parent in (path, *path.parents):
        if parent == directory.parent:
            break
        if parent.is_symlink() or getattr(parent, "is_junction", lambda: False)():
            raise ValueError("不允许升级链接目录或链接文件。")
    return path


def require_idle_instance(directory):
    for name in ("oneclick-run.lock", "campus-replay.lock", "login.lock",
                 "setup-cache/gnss-service-experiment.lock"):
        if (directory / name).exists():
            raise ValueError(f"实例存在活动或待处理的锁，拒绝升级：{directory.name}/{name}")


def build_code_upgrade(sources):
    """Plan every change and verify all existing copies before writing anything."""
    registry_path = BASE / "instances.json"
    if registry_path.is_symlink() or registry_path.resolve() != registry_path.absolute():
        raise ValueError("实例清单路径经过链接，拒绝升级。")
    registry_bytes = registry_path.read_bytes()
    registry = json.loads(registry_bytes)
    specs = registered_specs(registry)
    entries = registry["instances"]
    updated_registry = copy.deepcopy(registry)
    writes, originals, directories, changed_instances = {}, {registry_path: registry_bytes}, [], []
    allowed = set(SCRIPTS + ASSETS)
    for instance_id, avd, port in specs:
        directory = BASE / "instances" / instance_id
        if directory.resolve() != directory.absolute():
            raise ValueError("实例目录经过链接，拒绝升级。")
        who = identity(instance_id, avd, port)
        if not ownership_check(directory, directory / "instance-owner.json", who):
            raise ValueError(f"实例尚未配置，代码升级不会创建新设备：{instance_id}")
        require_idle_instance(directory)
        directories.append(directory)
        entry = next(entry for entry in entries if entry["id"] == instance_id)
        if (entry.get("avd_name") != avd or entry.get("serial") != f"emulator-{port}"
                or entry.get("port") != port or Path(entry.get("directory", "")) != directory):
            raise ValueError(f"实例清单身份不匹配：{instance_id}")
        manifest_path = local_owned_path(directory, "provision-manifest.json")
        manifest_bytes = manifest_path.read_bytes()
        if sha(manifest_bytes) != entry.get("provision_manifest_sha256"):
            raise ValueError(f"实例manifest与清单摘要不匹配：{instance_id}")
        recorded = json.loads(manifest_bytes)
        if (any(recorded.get(key) != value for key, value in who.items())
                or Path(recorded.get("directory", "")) != directory or recorded.get("port") != port):
            raise ValueError(f"实例manifest身份不匹配：{instance_id}")
        old_copies = recorded.get("copied_files")
        if not isinstance(old_copies, list) or len({entry.get("path") for entry in old_copies}) != len(old_copies):
            raise ValueError("旧manifest复制文件清单缺失或重复。")
        old_paths = {entry["path"] for entry in old_copies}
        if not old_paths.issubset(allowed) or not (allowed - SAFE_ADDITIVE_CODE_FILES).issubset(old_paths):
            raise ValueError("旧manifest不符合已知代码及公共资产白名单。")
        for item in old_copies:
            path = local_owned_path(directory, item["path"])
            data = path.read_bytes()
            if sha(data) != item.get("sha256") or len(data) != item.get("size"):
                raise ValueError(f"现有副本被未知修改，拒绝自动覆盖：{instance_id}/{item['path']}")
            originals[path] = data
        # Generated metadata is checked but never rewritten. AVD files are not
        # read or written here: the emulator legitimately adds runtime fields.
        for item in recorded.get("generated_files", []):
            generated = Path(item["path"])
            try:
                relative = generated.relative_to(directory)
            except ValueError:
                continue
            path = local_owned_path(directory, relative)
            if sha(path.read_bytes()) != item.get("sha256"):
                raise ValueError(f"实例元数据已变化，拒绝自动修补：{instance_id}/{relative}")
        fresh_copies = []
        for name, source in sources.items():
            if name not in allowed:
                raise ValueError(f"升级源超出白名单：{name}")
            path = local_owned_path(directory, name)
            output = generated_script(name, source, instance_id, avd, port) if name in SCRIPTS else source
            if name.endswith(".py"):
                compile(output, str(path), "exec")
            if name not in old_paths:
                if path.exists():
                    raise ValueError(f"新代码路径已有未知文件，拒绝覆盖：{instance_id}/{name}")
                originals[path] = None
            if name == "campus-track.csv" and originals[path] != output:
                raise ValueError("代码升级不允许改变校园CSV的任何字节。")
            if originals[path] != output:
                writes[path] = output
            fresh_copies.append({"path": name, "codegenerated_from": str(BASE / name),
                                 "source_sha256": sha(source), "sha256": sha(output), "size": len(output)})
        originals[manifest_path] = manifest_bytes
        if fresh_copies != old_copies:
            revised = copy.deepcopy(recorded)
            revised["copied_files"] = fresh_copies
            revised["code_updated_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
            revised["previous_manifest_sha256"] = sha(manifest_bytes)
            revised["code_upgrade_preserved_runtime_and_settings"] = True
            writes[manifest_path] = encoded_json(revised)
            new_entry = next(entry for entry in updated_registry["instances"] if entry["id"] == instance_id)
            new_entry["provision_manifest_sha256"] = sha(writes[manifest_path])
            changed_instances.append(instance_id)
    if changed_instances:
        writes[registry_path] = encoded_json(updated_registry)
    return {"writes": writes, "originals": originals, "directories": directories,
            "changed_instances": changed_instances, "registry": registry_path}


def apply_code_upgrade(plan):
    """Stage all bytes, archive old code, atomically replace, roll back on error."""
    if not plan["writes"]:
        return None
    def recheck():
        for directory in plan["directories"]:
            require_idle_instance(directory)
        for path, before in plan["originals"].items():
            if before is None:
                if path.exists():
                    raise ValueError(f"升级规划后出现未知文件：{path}")
            elif not path.is_file() or path.read_bytes() != before:
                raise ValueError(f"升级规划后文件已变化，未开始覆盖：{path}")
    recheck()
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    archive = BASE / "setup-cache" / "code-upgrades" / (stamp + "-" + uuid.uuid4().hex[:8])
    archive.mkdir(parents=True, exist_ok=False)
    for path, before in plan["originals"].items():
        if before is not None:
            backup = archive / "before" / path.relative_to(BASE)
            backup.parent.mkdir(parents=True, exist_ok=True)
            backup.write_bytes(before)
    staged = {}
    for path, data in plan["writes"].items():
        temporary = archive / "staged" / path.relative_to(BASE)
        temporary.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_bytes(data)
        staged[path] = temporary
    report = {"instances": plan["changed_instances"], "status": "staged",
              "changed_paths": [str(path.relative_to(BASE)) for path in plan["writes"]],
              "runtime_settings_accounts_and_avd_preserved": True}
    (archive / "upgrade.json").write_bytes(encoded_json(report))
    recheck()
    committed = []
    try:
        for path, temporary in staged.items():
            for directory in plan["directories"]:
                require_idle_instance(directory)
            local_owned_path(BASE, str(path.relative_to(BASE)))
            path.parent.mkdir(parents=True, exist_ok=True)
            local_owned_path(BASE, str(path.relative_to(BASE)))
            os.replace(temporary, path)
            committed.append(path)
        for path, expected in plan["writes"].items():
            if path.read_bytes() != expected:
                raise OSError(f"原子替换后内容核验失败：{path}")
    except BaseException:
        rollback_errors = []
        for path in reversed(committed):
            try:
                before = plan["originals"][path]
                if before is None:
                    path.unlink()
                else:
                    restore = archive / "rollback" / path.relative_to(BASE)
                    restore.parent.mkdir(parents=True, exist_ok=True)
                    restore.write_bytes(before)
                    os.replace(restore, path)
            except BaseException as exc:
                rollback_errors.append(str(exc))
        report.update(status="rollback_failed" if rollback_errors else "rolled_back", rollback_errors=rollback_errors)
        (archive / "upgrade.json").write_bytes(encoded_json(report))
        raise
    report["status"] = "completed"
    (archive / "upgrade.json").write_bytes(encoded_json(report))
    return archive


def build_provision(total=None, *, verify_only=False):
    """Plan additions and verify every registered device without touching state."""
    registry_path = BASE / "instances.json"
    registry_bytes = None
    previous = None
    if registry_path.exists():
        if registry_path.is_symlink() or registry_path.resolve() != registry_path.absolute():
            raise ValueError("实例清单路径经过链接，拒绝使用。")
        registry_bytes = registry_path.read_bytes()
        previous = json.loads(registry_bytes)
        existing_specs = registered_specs(previous)
    else:
        if verify_only:
            raise ValueError("实例清单尚未生成。")
        existing_specs = ()
    if total is not None:
        specs = specs_for_total(total)
        if previous and any(int(spec[0]) > total for spec in existing_specs):
            raise ValueError("指定总数小于已有实例，离线扩容不会删除设备。")
    else:
        specs = existing_specs if previous else SPECS
    settings = json.loads((BASE / "local_setup.json").read_text(encoding="utf-8-sig"))
    sdk = Path(settings["sdk_root"]).resolve(strict=True)
    for component in ("emulator/emulator.exe", "platform-tools/adb.exe", "system-images/android-35/google_apis/x86_64/system.img"):
        if not (sdk / component).is_file():
            raise ValueError(f"缺少已安装的本机组件：{component}")
    sources = read_sources()
    plans = [build_plan(*spec, sdk, sources) for spec in specs]
    old_entries = {entry["id"]: entry for entry in previous["instances"]} if previous else {}
    for plan in plans:
        if plan["id"] in old_entries:
            if not plan["existing"]:
                raise ValueError(f"已登记实例目录缺失，拒绝重新创建：{plan['id']}")
            plan["verified_files"] = verify(plan, old_entries[plan["id"]])
        elif plan["existing"]:
            raise ValueError(f"目标设备已存在但未登记，拒绝自动接管：{plan['id']}")
        elif verify_only:
            raise ValueError(f"实例尚未生成：{plan['id']}")
    registry = copy.deepcopy(previous) if previous else {
        "schema_version": 1, "owner": OWNER, "instances": [root_entry()]}
    registry["instances"].extend({key: value for key, value in plan.items()
                                  if key not in {"existing", "files", "verified_files"}}
                                 for plan in plans if plan["id"] not in old_entries)
    registry["instances"].sort(key=lambda entry: entry["id"])
    registered_specs(registry)
    return {"plans": plans, "registry": registry, "registry_path": registry_path,
            "registry_before": registry_bytes,
            "new_ids": [plan["id"] for plan in plans if not plan["existing"]]}


def apply_provision(plan):
    """Create new files exclusively; atomically register, or remove only ours.

    Existing AVDs, runtime files, locks and credentials are never opened for
    writing. Rollback removes the exact newly created files and empty folders;
    it never recursively deletes a device directory or touches Android userdata.
    """
    def registry_unchanged():
        path, before = plan["registry_path"], plan["registry_before"]
        if ((before is None and path.exists())
                or (before is not None and (not path.is_file() or path.read_bytes() != before))):
            raise ValueError("规划后实例清单发生变化，未修改已有设备。")
    registry_unchanged()
    additions = [item for item in plan["plans"] if not item["existing"]]
    if not additions and plan["registry_before"] is not None:
        return
    for item in additions:
        for path in item["files"]:
            if path.exists() or path.is_symlink() or path.resolve() != path.absolute():
                raise ValueError("规划后新增目标路径已出现或经过链接，拒绝覆盖。")
    made_files, made_directories = [], []
    temporary = BASE / (".instances-" + uuid.uuid4().hex + ".tmp")
    try:
        for item in additions:
            for path, data in item["files"].items():
                missing, ancestor = [], path.parent
                while not ancestor.exists():
                    missing.append(ancestor)
                    ancestor = ancestor.parent
                for folder in reversed(missing):
                    folder.mkdir()
                    made_directories.append(folder)
                if path.is_symlink() or path.resolve() != path.absolute():
                    raise ValueError("新增目标路径经过链接，拒绝写入。")
                with path.open("xb") as stream:
                    made_files.append(path)
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
            item["verified_files"] = verify(item)
        with temporary.open("xb") as stream:
            stream.write(encoded_json(plan["registry"]))
            stream.flush()
            os.fsync(stream.fileno())
        registry_unchanged()
        os.replace(temporary, plan["registry_path"])
    except BaseException as original_error:
        rollback_errors = []
        for path in reversed(made_files):
            try:
                path.unlink()
            except OSError:
                rollback_errors.append(str(path))
        for folder in reversed(made_directories):
            try:
                folder.rmdir()
            except OSError:
                pass  # Preserve anything that another process placed here.
        if rollback_errors:
            raise ValueError("新实例创建失败，部分新增文件需人工处理：" + ", ".join(rollback_errors)) from original_error
        raise
    finally:
        if temporary.exists():
            temporary.unlink()


def attach_shared_library(registry):
    """Register new local selectors without touching Android sessions."""
    import credential_store
    import shared_accounts
    try:
        if credential_store.shared_library_enabled(BASE):
            shared_accounts.initialize(BASE, registry["instances"])
    except credential_store.CredentialStoreError:
        raise ValueError("实例文件已保留，但共享账号库接入未完成；请核对账号库及任务状态后重试配置。") from None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true", help="只读校验清单内全部已有实例")
    parser.add_argument("--total-instances", type=int, help="明确扩容后的总台数（含01），范围1到20")
    parser.add_argument("--update-code", action="store_true", help="仅升级清单内已有额外实例代码，保留账户、AVD及运行设置")
    parser.add_argument("--dry-run", action="store_true", help="配合--update-code只做完整规划校验，不写任何文件")
    args = parser.parse_args(argv)
    if args.update_code:
        if args.verify or args.total_instances is not None:
            raise ValueError("--update-code不能与--verify或--total-instances同时使用。")
        plan = build_code_upgrade(read_sources())
        if args.dry_run:
            print(json.dumps({"instances": plan["changed_instances"], "changed_files": len(plan["writes"]),
                              "device_operations": 0, "files_written": 0}, ensure_ascii=False))
        else:
            archive = apply_code_upgrade(plan)
            print("实例代码已是最新。" if archive is None else f"实例代码升级完成；旧代码归档：{archive}")
        return 0
    if args.dry_run:
        raise ValueError("--dry-run仅用于--update-code。")
    plan = build_provision(args.total_instances, verify_only=args.verify)
    if not args.verify:
        apply_provision(plan)
        attach_shared_library(plan["registry"])
    for item in plan["plans"]:
        print(f"实例{item['id']} 离线就绪：{item['avd_name']} / {item['serial']}；"
              f"{item['verified_files']} 文件校验通过。", flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError) as exc:
        print(f"离线配置失败：{exc}", file=sys.stderr)
        raise SystemExit(1)
