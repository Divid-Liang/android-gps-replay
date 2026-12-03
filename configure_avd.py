"""Create only the GPS test virtual device owned by this setup."""
import json
import os
from pathlib import Path

BASE = Path(__file__).resolve().parent
NAME = "Codex_GPS_Test_API35"


def main():
    settings_path = BASE / "local_setup.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    sdk = Path(settings["sdk_root"]).resolve()
    image = sdk / "system-images" / "android-35" / "google_apis" / "x86_64"
    if not (image / "system.img").is_file() or not (sdk / "emulator" / "emulator.exe").is_file():
        raise RuntimeError("Official emulator and system image are not installed yet")
    avd_root = Path.home() / ".android" / "avd"
    avd = avd_root / (NAME + ".avd")
    marker = avd / "codex-gps-setup.json"
    if avd.exists() and not marker.is_file():
        raise RuntimeError("An existing device has no task ownership marker; refusing to overwrite")
    root_ini = avd_root / (NAME + ".ini")
    if root_ini.exists() and not marker.is_file():
        raise RuntimeError("An existing AVD entry is not owned by this setup")
    avd.mkdir(parents=True, exist_ok=True)
    (sdk / "platforms").mkdir(exist_ok=True)
    config = {
        "avd.ini.encoding": "UTF-8", "AvdId": NAME,
        "avd.ini.displayname": "GPS Test - Android 15",
        "abi.type": "x86_64", "hw.cpu.arch": "x86_64", "hw.cpu.ncore": "4",
        "hw.ramSize": "3072", "hw.gps": "yes", "hw.keyboard": "yes",
        "hw.gpu.enabled": "yes", "hw.gpu.mode": "auto", "hw.lcd.width": "720",
        "hw.lcd.height": "1280", "hw.lcd.density": "320", "hw.lcd.depth": "32",
        "hw.initialOrientation": "portrait", "hw.mainKeys": "no",
        "hw.sdCard": "no", "hw.audioInput": "no", "hw.audioOutput": "no",
        "hw.camera.back": "none", "hw.camera.front": "none", "hw.accelerometer": "yes",
        "hw.sensors.orientation": "yes", "hw.sensors.proximity": "yes",
        "disk.dataPartition.size": "4G", "tag.id": "google_apis", "tag.display": "Google APIs",
        "PlayStore.enabled": "false", "image.sysdir.1": "system-images/android-35/google_apis/x86_64/",
        "showDeviceFrame": "no", "skin.name": "720x1280", "skin.dynamic": "yes",
        "runtime.network.latency": "none", "runtime.network.speed": "full",
        "fastboot.forceColdBoot": "yes", "fastboot.forceFastBoot": "no",
    }
    (avd / "config.ini").write_text("".join(f"{key}={value}\n" for key, value in config.items()), encoding="utf-8")
    root_ini.write_text(f"avd.ini.encoding=UTF-8\npath={avd}\npath.rel=avd/{NAME}.avd\ntarget=android-35\n", encoding="utf-8")
    marker.write_text(json.dumps({"owner": "android-gps-replay", "avd_name": NAME, "sdk_root": str(sdk)}, indent=2), encoding="utf-8")
    settings.update({"avd_name": NAME, "avd_dir": str(avd), "console_port": 5560,
                     "configured_for": "local emulator GPS replay", "platform_submission_verified": False})
    settings_path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    print("AVD configured: " + NAME)


if __name__ == "__main__":
    main()
