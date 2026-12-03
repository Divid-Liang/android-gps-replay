"""Install checksum-verified official SDK archives into the current user's SDK."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import threading
import time
import urllib.request
import zipfile

BASE = Path(__file__).resolve().parent
CACHE = BASE / "setup-cache"
SDK = Path(os.environ["LOCALAPPDATA"]) / "Android"
LOCK = threading.Lock()


def log(message):
    with LOCK:
        print(message, flush=True)


def digest(path):
    hasher = hashlib.sha1()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def download(item):
    target = CACHE / item["relative_url"]
    expected = item["size"]
    if target.is_file():
        if target.stat().st_size == expected and digest(target) == item["checksum"]:
            log("Verified cached " + target.name)
            return target
        raise RuntimeError("Existing archive failed verification: " + str(target))
    parts = CACHE / (target.name + ".parts")
    parts.mkdir(exist_ok=True)
    block = 4 * 1024 * 1024
    ranges = [(start, min(expected - 1, start + block - 1)) for start in range(0, expected, block)]

    def fetch(bounds):
        start, end = bounds
        part = parts / f"{start:012d}.part"
        needed = end - start + 1
        if part.is_file() and part.stat().st_size == needed:
            return needed
        for attempt in range(4):
            try:
                request = urllib.request.Request(item["url"], headers={"Range": f"bytes={start}-{end}", "User-Agent": "AndroidSDK-Setup/1.0"})
                with urllib.request.urlopen(request, timeout=45) as response:
                    wanted = f"bytes {start}-{end}/{expected}"
                    if response.status != 206 or response.headers.get("Content-Range") != wanted:
                        raise RuntimeError("Unexpected range response")
                    received = 0
                    with part.open("wb") as handle:
                        while True:
                            chunk = response.read(256 * 1024)
                            if not chunk:
                                break
                            received += len(chunk)
                            if received > needed:
                                raise RuntimeError("Range exceeds expected size")
                            handle.write(chunk)
                if part.stat().st_size != needed:
                    raise RuntimeError("Incomplete range")
                return needed
            except Exception as exc:
                if attempt == 3:
                    raise
                log(f"Retrying range {start} of {target.name}: {type(exc).__name__}: {exc}")
        raise RuntimeError("Unreachable")

    log("Segmented download: " + target.name)
    completed = 0
    last_log = time.monotonic()
    with ThreadPoolExecutor(max_workers=16) as executor:
        for future in as_completed([executor.submit(fetch, bounds) for bounds in ranges]):
            completed += future.result()
            if time.monotonic() - last_log >= 15 or completed == expected:
                log(f"Progress {target.name}: {completed / expected:.1%} ({completed // 1048576} MiB)")
                last_log = time.monotonic()
    partial = target.with_suffix(target.suffix + ".assembled")
    with partial.open("wb") as output:
        for start, end in ranges:
            with (parts / f"{start:012d}.part").open("rb") as handle:
                while True:
                    chunk = handle.read(1024 * 1024)
                    if not chunk:
                        break
                    output.write(chunk)
    log("Checking SHA-1: " + target.name)
    if partial.stat().st_size != expected or digest(partial) != item["checksum"]:
        raise RuntimeError("Official checksum mismatch: " + target.name)
    partial.replace(target)
    log("Download verified: " + target.name)
    for start, end in ranges:
        part = (parts / f"{start:012d}.part").resolve()
        if not part.is_relative_to(CACHE.resolve()):
            raise RuntimeError("Unexpected cache location")
        part.unlink()
    parts.rmdir()
    return target


def extract_checked(archive, destination, top):
    root = destination.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as package:
        for entry in package.infolist():
            relative = Path(entry.filename.replace("\\", "/"))
            resolved = (destination / relative).resolve()
            if not resolved.is_relative_to(root) or not relative.parts or relative.parts[0] != top:
                raise RuntimeError("Unexpected archive path: " + entry.filename)
        log("Extracting " + archive.name)
        package.extractall(destination)
    log("Installed " + archive.name)


def main():
    CACHE.mkdir(parents=True, exist_ok=True)
    meta = json.loads((CACHE / "official-sdk-metadata.json").read_text(encoding="utf-8"))
    emulator = next(p for p in meta["repository2-3"]["packages"] if p["channel"]["ref"] == "channel-0")
    image = next(p for p in meta["sys-img2-3"]["packages"] if p["package"] == "system-images;android-35;google_apis;x86_64" and p["channel"]["ref"] == "channel-0")
    items = [emulator["archives"][0], image["archives"][0]]
    image_root = SDK / "system-images" / "android-35" / "google_apis"
    destinations = [(SDK, "emulator"), (image_root, "x86_64")]
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = {executor.submit(download, item): destinations[index] for index, item in enumerate(items)}
        for future in as_completed(futures):
            destination, top = futures[future]
            extract_checked(future.result(), destination, top)
    report = {"sdk_root": str(SDK), "emulator": emulator, "image": image, "archives_verified": True}
    (BASE / "local_setup.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    log("Official emulator and system image installation complete.")


if __name__ == "__main__":
    main()
