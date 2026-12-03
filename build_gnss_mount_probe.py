"""Build a fixed-target Linux x86_64 mount probe without a toolchain.

Equivalent syscall: mount(NULL, TARGET, NULL, 0x1025, NULL).
Flags: MS_BIND | MS_REMOUNT | MS_RDONLY | MS_NODEV. This operates only on
an existing bind at TARGET. The Python experiment controller validates
ownership before executing it and verifies the resulting mount flags.
The probe takes no arguments and has no general command execution.
"""
import hashlib
import json
from pathlib import Path
import struct


BASE = Path(__file__).resolve().parent / "setup-cache"
TARGET = b"/vendor/bin/hw/android.hardware.gnss-service.ranchu\0"


def build():
    # Linux x86_64 syscall registers: rax=number; rdi,rsi,rdx,r10,r8=args.
    code = bytearray.fromhex(
        "31ff"                  # xor edi,edi: source=NULL
        "488d3500000000"        # lea rsi,[rip+target]
        "31d2"                  # xor edx,edx: type=NULL
        "41ba25100000"          # mov r10d,0x1025: bind remount ro nodev
        "4531c0"                # xor r8d,r8d: data=NULL
        "b8a5000000"            # mov eax,165: __NR_mount
        "0f05"                  # syscall
        "f7d8"                  # neg eax: errno or zero
        "89c7"                  # mov edi,eax: exit status
        "b83c000000"            # mov eax,60: __NR_exit
        "0f05"                  # syscall
    )
    struct.pack_into("<i", code, 5, len(code) - 9)
    base_address, code_offset = 0x400000, 0x100
    size = code_offset + len(code) + len(TARGET)
    ident = b"\x7fELF\x02\x01\x01" + b"\0" * 9
    header = struct.pack("<16sHHIQQQIHHHHHH", ident, 2, 62, 1,
                         base_address + code_offset, 64, 0, 0, 64, 56, 1, 0, 0, 0)
    segment = struct.pack("<IIQQQQQQ", 1, 5, 0, base_address,
                          base_address, size, size, 0x1000)
    image = header + segment
    image += b"\0" * (code_offset - len(image)) + code + TARGET
    assert len(image) == size
    path = BASE / "remount-gnss-bind-x86_64"
    path.write_bytes(image)
    manifest = {"sha256": hashlib.sha256(image).hexdigest(), "size": size,
                "target": TARGET[:-1].decode(), "architecture": "x86_64",
                "mount_syscall": 165, "flags": 0x1025,
                "code_offset": code_offset, "code_hex": code.hex(),
                "source": "build_gnss_mount_probe.py"}
    (BASE / "remount-gnss-bind-manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    build()
