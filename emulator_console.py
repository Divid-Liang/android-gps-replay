"""Authenticated, loopback-only compatibility for two Android console commands.

Ordinary ADB remains the first choice. A failed console transport can fall back
to IPv6 loopback; every such connection verifies its AVD against the selected
ADB transport before accepting a command. This module never reads account data.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import re
import socket
import subprocess
import threading
import time
from typing import Mapping, Sequence


class ConsoleError(RuntimeError):
    pass


class ConsoleTransportError(ConsoleError):
    pass


_IPV6_TRANSPORTS: set[tuple[str, str]] = set()
_CACHE_LOCK = threading.Lock()
_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", re.ASCII)
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,200}")
_KO = re.compile(r"^\s*KO(?:\s|:|$)", re.MULTILINE | re.IGNORECASE)
_HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def is_console_command(arguments: Sequence[str]) -> bool:
    """Recognize only the argument placement used by the existing launchers."""
    return len(arguments) >= 5 and arguments[1] == "-s" and arguments[3] == "emu"


def _parse(arguments: Sequence[str]) -> tuple[str, int, list[str]]:
    if not is_console_command(arguments):
        raise ValueError("不是受支持的模拟器控制台调用。")
    serial = str(arguments[2])
    match = re.fullmatch(r"emulator-(\d{4})", serial)
    port = int(match[1]) if match else 0
    if port < 5554 or port > 5682 or port % 2:
        raise ValueError("模拟器控制台只接受本机标准 Emulator 的偶数端口。")
    command = list(arguments[4:])
    if command == ["avd", "name"]:
        return serial, port, command
    if command[:2] != ["geo", "fix"] or not 5 <= len(command) <= 7:
        raise ValueError("兼容连接仅允许查询设备名称和标准 GPS 定位命令。")
    numbers = command[2:]
    if any(not isinstance(value, str) or len(value) > 64 or not _NUMBER.fullmatch(value)
           for value in numbers):
        raise ValueError("GPS 定位参数格式无效。")
    values = [float(value) for value in numbers]
    if not all(math.isfinite(value) for value in values):
        raise ValueError("GPS 定位参数必须是有限数字。")
    if not -180 <= values[0] <= 180 or not -90 <= values[1] <= 90:
        raise ValueError("GPS 经纬度超出范围。")
    if len(numbers) >= 4 and (not re.fullmatch(r"\d+", numbers[3]) or not 1 <= values[3] <= 12):
        raise ValueError("GPS 卫星数必须是 1 到 12 的整数。")
    if len(numbers) == 5 and values[4] < 0:
        raise ValueError("GPS 速度不能为负。")
    return serial, port, command


def _remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise ConsoleTransportError("模拟器控制台连接超时。")
    return seconds


def _completed_text(completed) -> str:
    return "\n".join(part.strip() for part in (completed.stdout, completed.stderr) if part and part.strip())


def _validate_response(output: str, command: Sequence[str]) -> str:
    if _KO.search(output):
        raise ConsoleError("模拟器控制台拒绝了命令，未切换连接。")
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines or lines[-1] != "OK":
        raise ConsoleError("模拟器控制台未返回有效的完成确认。")
    if list(command) == ["avd", "name"]:
        if len(lines) != 2 or not _NAME.fullmatch(lines[0]):
            raise ConsoleError("模拟器控制台没有返回唯一有效的设备名称。")
    elif lines != ["OK"]:
        raise ConsoleError("模拟器控制台的定位确认格式异常。")
    return "\n".join(lines)


def _connection_failure(output: str) -> bool:
    # Authentication and command errors must never trigger another transport.
    if re.search(r"auth|permission|unauthori[sz]ed|unknown command", output, re.IGNORECASE):
        return False
    return bool(re.search(
        r"could not connect to TCP port|cannot connect to|failed to connect to|"
        r"connection (?:refused|reset|closed)|error:\s*closed\b|unexpected EOF|"
        r"connect(?:ion)? (?:timed out|timeout)", output, re.IGNORECASE))


class _Console:
    def __init__(self, connection, deadline: float):
        self.connection, self.deadline = connection, deadline
        self.pending = b""

    def read_response(self) -> str:
        lines = []
        size = 0
        while True:
            while b"\n" not in self.pending:
                self.connection.settimeout(_remaining(self.deadline))
                data = self.connection.recv(4096)
                if not data:
                    raise ConsoleTransportError("本机模拟器控制台提前断开连接。")
                self.pending += data
                if len(self.pending) + size > 16384:
                    raise ConsoleError("本机模拟器控制台响应过长。")
            raw, self.pending = self.pending.split(b"\n", 1)
            size += len(raw) + 1
            if size > 16384:
                raise ConsoleError("本机模拟器控制台响应过长。")
            try:
                line = raw.decode("utf-8").strip()
            except UnicodeDecodeError:
                raise ConsoleError("本机模拟器控制台响应编码异常。") from None
            if line:
                lines.append(line)
            if line == "OK" or _KO.match(line):
                return "\n".join(lines)

    def command(self, command: str) -> str:
        self.connection.settimeout(_remaining(self.deadline))
        self.connection.sendall((command + "\n").encode("ascii"))
        return self.read_response()


def _local_token() -> str:
    # Never trust a path printed by the console, or echo token material/errors.
    try:
        path = Path.home() / ".emulator_console_auth_token"
        if path.stat().st_size > 512:
            raise ValueError("invalid token size")
        token = path.read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[A-Za-z0-9+/=_-]{1,256}", token):
            raise ValueError("invalid token format")
        return token
    except (OSError, ValueError, UnicodeError):
        raise ConsoleError("无法安全读取本机模拟器控制台认证文件。") from None


def _adb_name(adb: str, serial: str, env, deadline: float) -> str:
    try:
        result = subprocess.run(
            [adb, "-s", serial, "shell", "getprop", "ro.boot.qemu.avd_name"],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=min(3.0, _remaining(deadline)), creationflags=_HIDDEN,
            check=False, shell=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ConsoleError("无法通过安卓连接核验模拟器名称，未发送控制台命令。") from exc
    name = result.stdout.strip()
    if result.returncode or not _NAME.fullmatch(name):
        raise ConsoleError("安卓连接没有返回有效的模拟器名称，未发送控制台命令。")
    return name


def _ipv6_command(adb: str, serial: str, port: int, command: list[str], env,
                  deadline: float) -> str:
    effective_env: Mapping[str, str] = os.environ if env is None else env
    if any(effective_env.get(key) for key in (
        "ADB_SERVER_SOCKET", "ANDROID_ADB_SERVER_ADDRESS", "ANDROID_ADB_SERVER_PORT", "ADB_SERVER_PORT",
    )):
        raise ConsoleError("检测到自定义安卓连接服务，不能安全使用本机控制台兼容连接。")
    expected_name = _adb_name(adb, serial, env, deadline)
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as connection:
            connection.settimeout(_remaining(deadline))
            connection.connect(("::1", port, 0, 0))
            console = _Console(connection, deadline)
            greeting = console.read_response()
            if "Android Console" not in greeting or _KO.search(greeting):
                raise ConsoleError("本机端口未提供有效的 Android Console，未执行操作。")
            if "Authentication required" not in greeting:
                raise ConsoleError("本机控制台未启用预期认证，未执行操作。")
            try:
                auth_response = console.command("auth " + _local_token())
            except (ConsoleError, OSError):
                raise ConsoleError("本机模拟器控制台认证失败，未执行操作。") from None
            # Do not expose the response to auth: a hostile endpoint could echo it.
            auth_lines = [line.strip() for line in auth_response.splitlines() if line.strip()]
            if not auth_lines or auth_lines[-1] != "OK" or any(line not in {
                "OK", "Android Console: type 'help' for a list of commands",
            } for line in auth_lines):
                raise ConsoleError("本机模拟器控制台认证失败，未执行操作。")
            identity = _validate_response(console.command("avd name"), ["avd", "name"])
            actual_name = identity.splitlines()[0]
            if actual_name != expected_name:
                raise ConsoleError("控制台与所选安卓设备名称不一致，未执行操作。")
            if command == ["avd", "name"]:
                return identity
            return _validate_response(console.command(" ".join(command)), command)
    except OSError as exc:
        raise ConsoleTransportError("无法连接本机 IPv6 模拟器控制台。") from exc


def run_console_command(arguments: Sequence[str], timeout: float = 10.0, *, env=None) -> str:
    """Run a supported adb emu command, with authenticated IPv6 fallback."""
    seconds = float(timeout)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("控制台超时秒数必须是有限正数。")
    serial, port, command = _parse(arguments)
    arguments = [str(value) for value in arguments]
    deadline = time.monotonic() + seconds
    key = (str(Path(arguments[0]).resolve()), serial)
    with _CACHE_LOCK:
        use_ipv6 = key in _IPV6_TRANSPORTS
    if not use_ipv6:
        try:
            result = subprocess.run(
                arguments, env=env, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=min(2.0, seconds * 0.4), check=False,
                shell=False, creationflags=_HIDDEN,
            )
        except subprocess.TimeoutExpired as exc:
            partial = "\n".join(value.decode("utf-8", "replace") if isinstance(value, bytes)
                                else value or "" for value in (exc.stdout, exc.stderr))
            if _KO.search(partial) or re.search(r"auth|unauthori[sz]ed", partial, re.IGNORECASE):
                raise ConsoleError("模拟器控制台明确拒绝了操作，未切换连接。") from None
        except OSError as exc:
            raise ConsoleError("无法执行安卓连接工具。") from exc
        else:
            output = _completed_text(result)
            if _KO.search(output):
                raise ConsoleError("模拟器控制台拒绝了命令，未切换连接。")
            if result.returncode == 0 and output:
                return _validate_response(output, command)
            if not (not output and result.returncode == 0) and not _connection_failure(output):
                raise ConsoleError(f"安卓控制台调用失败（状态 {result.returncode}），未切换连接。")
    try:
        output = _ipv6_command(arguments[0], serial, port, command, env, deadline)
    except ConsoleTransportError:
        with _CACHE_LOCK:
            _IPV6_TRANSPORTS.discard(key)
        raise
    with _CACHE_LOCK:
        _IPV6_TRANSPORTS.add(key)
    return output
