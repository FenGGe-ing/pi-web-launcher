"""Small Windows named-mutex wrapper used to serialize launcher updates."""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes


ERROR_ALREADY_EXISTS = 183
INFINITE = 0xFFFFFFFF
WAIT_OBJECT_0 = 0


class NamedMutex:
    """Own a per-user mutex without requiring administrator privileges."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.handle: int | None = None
        self.already_exists = False

    def acquire(self) -> bool:
        if os.name != "nt":
            # The launcher only ships on Windows. This fallback keeps unit tests
            # and static analysis usable on other hosts.
            self.handle = 1
            return True

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_mutex = kernel32.CreateMutexW
        create_mutex.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
        create_mutex.restype = wintypes.HANDLE
        handle = create_mutex(None, True, self.name)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self.handle = int(handle)
        self.already_exists = ctypes.get_last_error() == ERROR_ALREADY_EXISTS
        if self.already_exists:
            kernel32.CloseHandle(wintypes.HANDLE(self.handle))
            self.handle = None
        return not self.already_exists

    def release(self) -> None:
        if not self.handle:
            return
        if os.name == "nt" and self.handle != 1:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.ReleaseMutex(wintypes.HANDLE(self.handle))
            kernel32.CloseHandle(wintypes.HANDLE(self.handle))
        self.handle = None

    def __enter__(self) -> "NamedMutex":
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()
