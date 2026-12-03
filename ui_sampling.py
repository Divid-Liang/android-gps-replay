"""Bounded cross-process UI sampling and OCR scheduling; contains no Android calls."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import hashlib
import os
from pathlib import Path
import threading
import time


class SamplingBusy(RuntimeError):
    code = "page_busy"


_LOCAL_LOCKS = {}
_LOCAL_GUARD = threading.Lock()


def _name(kind, base=None, serial=None):
    # User-local kernel objects do not expose account names or screen contents.
    value = "ocr-v1" if kind == "ocr" else str(Path(base).resolve()).casefold() + "|" + str(serial)
    return "Local\\CodexUi_" + kind + "_" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


@contextmanager
def _gate(kind, *, base=None, serial=None, timeout=35, cancelled=None):
    name = _name(kind, base, serial)
    deadline = time.monotonic() + max(0, timeout)
    acquired = False
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel.CreateMutexW.restype = ctypes.c_void_p
        kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        kernel.WaitForSingleObject.restype = ctypes.c_ulong
        kernel.ReleaseMutex.argtypes = [ctypes.c_void_p]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel.WaitForMultipleObjects.argtypes = [ctypes.c_ulong, ctypes.POINTER(ctypes.c_void_p), ctypes.c_bool, ctypes.c_ulong]
        kernel.WaitForMultipleObjects.restype = ctypes.c_ulong
        # Two owned mutex slots limit OCR to two processes and are automatically
        # abandoned/recoverable if a process dies. A counting semaphore would
        # leak a permit when a worker is terminated during OCR.
        handles = [kernel.CreateMutexW(None, False, name + "_" + str(i)) for i in range(2 if kind == "ocr" else 1)]
        handle = None
        if not all(handles):
            for value in handles:
                if value:
                    kernel.CloseHandle(value)
            raise SamplingBusy("界面采样调度暂不可用，请稍后重试。")
        try:
            while True:
                if cancelled and cancelled():
                    raise SamplingBusy("界面读取已取消。")
                array = (ctypes.c_void_p * len(handles))(*handles)
                wait = kernel.WaitForMultipleObjects(len(handles), array, False, 100)
                index = wait if 0 <= wait < len(handles) else wait - 0x80
                if 0 <= index < len(handles):
                    handle = handles[index]
                    acquired = True
                    break
                if wait != 0x102 or time.monotonic() >= deadline:
                    raise SamplingBusy("界面正在读取，请稍后重试；模拟器连接未被判定为断开。")
            yield
        finally:
            if acquired:
                kernel.ReleaseMutex(handle)
            for value in handles:
                kernel.CloseHandle(value)
    else:
        # Non-Windows fallback supports isolated unit tests; this deployment is Windows.
        with _LOCAL_GUARD:
            lock = _LOCAL_LOCKS.setdefault(name, threading.BoundedSemaphore(2) if kind == "ocr" else threading.RLock())
        while not acquired:
            if cancelled and cancelled():
                raise SamplingBusy("界面读取已取消。")
            acquired = lock.acquire(timeout=.1)
            if not acquired and time.monotonic() >= deadline:
                raise SamplingBusy("界面正在读取，请稍后重试。")
        try:
            yield
        finally:
            lock.release()


def sample(base, serial, *, timeout=25, cancelled=None):
    return _gate("sample", base=base, serial=serial, timeout=timeout, cancelled=cancelled)


def ocr_slot(*, timeout=35, cancelled=None):
    return _gate("ocr", timeout=timeout, cancelled=cancelled)
