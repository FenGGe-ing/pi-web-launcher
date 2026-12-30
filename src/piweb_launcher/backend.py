"""PiWeb backend process lifecycle and readiness management.

The launcher deliberately invokes ``node.exe`` and PiWeb's JavaScript entry
point directly.  No command shell, npm shim, or user-controlled command string
is involved.
"""

from __future__ import annotations

import ctypes
import http.client
import io
import os
import re
import signal
import socket
import subprocess
import threading
import time
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

try:
    from ctypes import wintypes
except ImportError:  # pragma: no cover - ctypes always provides this on CPython
    wintypes = None  # type: ignore[assignment]

from .models import RuntimeInfo


DEFAULT_HOST = "localhost"
DEFAULT_PORT = 30141
DEFAULT_READY_TIMEOUT = 20.0
DEFAULT_CONNECT_TIMEOUT = 0.25
DEFAULT_POLL_INTERVAL = 0.10
PROBE_MAX_BYTES = 32 * 1024
DEFAULT_LOG_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_LOG_BACKUPS = 3
BACKEND_CONSOLE_LOG_ENV = "PIWEB_BACKEND_LOG_PATH"


_POWERSHELL_TAIL_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$logPath = [Environment]::GetEnvironmentVariable(
    'PIWEB_BACKEND_LOG_PATH',
    'Process'
)
if ([string]::IsNullOrWhiteSpace($logPath)) {
    throw 'PiWeb backend log path is unavailable.'
}
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$Host.UI.RawUI.WindowTitle = 'PiWeb 后台命令行'
Write-Host ('PiWeb 后台日志：' + $logPath) -ForegroundColor Cyan
Write-Host '实时输出中。按 Ctrl+C 停止跟踪；关闭此窗口不会停止 PiWeb 服务。' `
    -ForegroundColor DarkGray
Write-Host ''
Get-Content -LiteralPath $logPath -Encoding UTF8 -Tail 200 -Wait
""".strip()


@dataclass(frozen=True, slots=True)
class BackendSnapshot:
    """A thread-safe, immutable view of the managed backend."""

    running: bool
    ready: bool
    existing_service: bool
    host: str
    port: int
    pid: int | None
    url: str
    last_error: str | None = None


@dataclass(frozen=True, slots=True)
class BackendEvent:
    """Lifecycle event suitable for forwarding to a UI status area."""

    kind: str
    message: str
    detail: str | None = None


def _connect_host(host: str) -> str:
    """Map bind-all addresses to a local address suitable for probing."""

    normalized = host.strip()
    if normalized in {"", "0.0.0.0", "*", "+"}:
        return "127.0.0.1"
    if normalized in {"::", "[::]"}:
        return "::1"
    if normalized.startswith("[") and normalized.endswith("]"):
        return normalized[1:-1]
    return normalized


def build_url(host: str, port: int) -> str:
    """Return the browser URL for a validated target."""

    _validate_target(host, port)
    browser_host = _connect_host(host)
    if ":" in browser_host and not browser_host.startswith("["):
        browser_host = f"[{browser_host}]"
    return f"http://{browser_host}:{int(port)}"


def is_tcp_ready(
    host: str,
    port: int,
    *,
    timeout: float = DEFAULT_CONNECT_TIMEOUT,
) -> bool:
    """Return whether a TCP listener currently accepts local connections."""

    try:
        _validate_target(host, port)
        with socket.create_connection(
            (_connect_host(host), int(port)),
            timeout=max(0.01, float(timeout)),
        ):
            return True
    except (OSError, TypeError, ValueError):
        return False


def _probe_piweb(host: str, port: int, *, timeout: float) -> bool | None:
    """None means no connection. False means occupied but not verified."""

    try:
        authority = build_url(host, port).removeprefix("http://")
        if "@" in authority:
            return False
        timeout = max(0.01, float(timeout))
        sock = socket.create_connection((_connect_host(host), int(port)), timeout)
    except (OSError, TypeError, ValueError):
        return None

    # Only fetch the root page. HTTP/1.0 avoids chunk framing. Read a bounded
    # prefix under one deadline, even for a listener trickling partial headers.
    try:
        with sock:
            deadline = time.monotonic() + timeout
            request = f"GET / HTTP/1.0\r\nHost: {authority}\r\nConnection: close\r\n\r\n"
            sock.sendall(request.encode("ascii"))
            data = bytearray()
            while len(data) < PROBE_MAX_BYTES:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                sock.settimeout(remaining)
                chunk = sock.recv(min(8192, PROBE_MAX_BYTES - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if b"</head>" in data or (
                    b"\r\n\r\n" in data
                    and not data.startswith((b"HTTP/1.0 200", b"HTTP/1.1 200"))
                ):
                    break
        head, boundary, page = bytes(data).partition(b"\r\n\r\n")
        status, _, fields = head.partition(b"\r\n")
        match = re.fullmatch(rb"HTTP/1\.[01] (200|401)(?: .*)?", status)
        if not boundary or not match:
            return False
        headers = http.client.parse_headers(io.BytesIO(fields))
        if match[1] == b"401":
            # Pi Web 0.8.11 sends no HTML here. Match its full challenge,
            # keeping the realm case- and whitespace-sensitive.
            challenges = headers.get_all("WWW-Authenticate", [])
            return len(challenges) == 1 and bool(re.fullmatch(
                r'(?i:Basic[ \t]+realm)="Pi Web"[ \t]*,[ \t]*(?i:charset="UTF-8")',
                challenges[0].strip(),
            ))
        return (
            headers.get_content_type() == "text/html"
            and bool(re.search(rb"<title\b[^>]*>\s*Pi\s*Web\s*</title>", page, re.I))
            and bool(re.search(
                rb"""<(?:script|link)\b[^>]*\s(?:src|href)=["']/_next/static/[^"']+["']""",
                page,
                re.I,
            ))
        )
    except (OSError, ValueError, http.client.HTTPException):
        return False


def is_piweb_ready(
    host: str, port: int, *, timeout: float = DEFAULT_CONNECT_TIMEOUT
) -> bool:
    """Check Pi Web identity without credentials, proxies or redirects."""

    return _probe_piweb(host, port, timeout=timeout) is True


def build_backend_command(
    node_exe: Path | str,
    entry_path: Path | str,
    host: str,
    port: int,
    extra_args: Sequence[str] = (),
) -> list[str]:
    """Build the direct Node invocation used by :class:`BackendManager`."""

    _validate_target(host, port)
    node = Path(node_exe)
    entry = Path(entry_path)
    if not str(node):
        raise ValueError("node executable is required")
    if not str(entry):
        raise ValueError("PiWeb entry path is required")
    return [
        str(node),
        str(entry),
        "--hostname",
        host.strip(),
        "--port",
        str(int(port)),
        *[str(argument) for argument in extra_args],
    ]


def build_backend_console_command(powershell_exe: Path | str) -> list[str]:
    """Build the PowerShell command used by the live backend console.

    The log path is deliberately absent from the command line.  It is passed
    in a child-only environment variable and consumed via ``-LiteralPath`` so
    spaces and PowerShell metacharacters can never turn into script content.
    """

    executable = Path(powershell_exe)
    if not str(executable):
        raise ValueError("PowerShell executable is required")
    return [
        str(executable),
        "-NoLogo",
        "-NoProfile",
        "-NoExit",
        "-Command",
        _POWERSHELL_TAIL_SCRIPT,
    ]


def rotate_log_files(
    path: Path | str,
    *,
    backup_count: int = DEFAULT_LOG_BACKUPS,
) -> None:
    """Rotate ``path`` to ``.1`` and retain a bounded number of backups."""

    log_path = Path(path)
    backups = max(0, int(backup_count))
    if backups == 0:
        try:
            log_path.unlink()
        except FileNotFoundError:
            pass
        return
    oldest = log_path.with_name(f"{log_path.name}.{backups}")
    try:
        oldest.unlink()
    except FileNotFoundError:
        pass
    for index in range(backups - 1, 0, -1):
        source = log_path.with_name(f"{log_path.name}.{index}")
        destination = log_path.with_name(f"{log_path.name}.{index + 1}")
        try:
            os.replace(source, destination)
        except FileNotFoundError:
            pass
    try:
        os.replace(log_path, log_path.with_name(f"{log_path.name}.1"))
    except FileNotFoundError:
        pass


class _RotatingLog:
    """Small line-oriented log sink that can rotate while Node is running."""

    def __init__(
        self,
        path: Path,
        max_bytes: int,
        backup_count: int,
    ) -> None:
        self.path = path
        self.max_bytes = max(1, int(max_bytes))
        self.backup_count = max(0, int(backup_count))
        self._lock = threading.Lock()
        self._stream: TextIO | None = None

    def open(self) -> None:
        with self._lock:
            if self._stream is not None:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists() and self.path.stat().st_size >= self.max_bytes:
                rotate_log_files(self.path, backup_count=self.backup_count)
            self._stream = self.path.open(
                "a",
                encoding="utf-8",
                errors="replace",
                buffering=1,
                newline="",
            )

    def write(self, text: str) -> None:
        encoded_size = len(text.encode("utf-8", errors="replace"))
        with self._lock:
            if self._stream is None:
                return
            try:
                current_size = self._stream.buffer.tell()
            except (OSError, ValueError):
                current_size = 0
            if current_size and current_size + encoded_size > self.max_bytes:
                self._stream.close()
                self._stream = None
                rotate_log_files(self.path, backup_count=self.backup_count)
                self._stream = self.path.open(
                    "a",
                    encoding="utf-8",
                    errors="replace",
                    buffering=1,
                    newline="",
                )
            self._stream.write(text)
            self._stream.flush()

    def close(self) -> None:
        with self._lock:
            stream, self._stream = self._stream, None
            if stream is not None:
                try:
                    stream.flush()
                finally:
                    stream.close()


class _WindowsJob:
    """A Job Object configured to kill the complete process tree on close."""

    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class _EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        pass

    _EXTENDED_LIMIT_INFORMATION._fields_ = [
        ("BasicLimitInformation", _BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]

    def __init__(self) -> None:
        if os.name != "nt" or wintypes is None:
            raise OSError("Windows Job Objects are unavailable")
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = (
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        )
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = (
            wintypes.HANDLE,
            wintypes.HANDLE,
        )
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        self._kernel32 = kernel32
        self._handle = kernel32.CreateJobObjectW(None, None)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())
        information = self._EXTENDED_LIMIT_INFORMATION()
        information.BasicLimitInformation.LimitFlags = (
            self.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        )
        if not kernel32.SetInformationJobObject(
            self._handle,
            self.JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(information),
            ctypes.sizeof(information),
        ):
            error = ctypes.get_last_error()
            kernel32.CloseHandle(self._handle)
            self._handle = None
            raise ctypes.WinError(error)

    def assign(self, process: subprocess.Popen[str]) -> None:
        if self._handle is None:
            raise OSError("job is closed")
        process_handle = getattr(process, "_handle", None)
        if process_handle is None:
            raise OSError("process does not expose a Windows handle")
        if not self._kernel32.AssignProcessToJobObject(
            self._handle,
            wintypes.HANDLE(int(process_handle)),
        ):
            raise ctypes.WinError(ctypes.get_last_error())

    def terminate(self, exit_code: int = 1) -> None:
        if self._handle is not None:
            self._kernel32.TerminateJobObject(self._handle, exit_code)

    def close(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            self._kernel32.CloseHandle(handle)


class BackendManager:
    """Start, observe, and stop one PiWeb backend.

    ``start`` is intentionally synchronous: callers normally run it on their
    bootstrap worker, and it only succeeds after Pi Web responds. Status
    and console callbacks are emitted from worker threads.
    """

    def __init__(
        self,
        log_path: Path | str,
        *,
        readiness_timeout: float = DEFAULT_READY_TIMEOUT,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        log_max_bytes: int = DEFAULT_LOG_MAX_BYTES,
        log_backups: int = DEFAULT_LOG_BACKUPS,
        on_output: Callable[[str], None] | None = None,
        on_event: Callable[[BackendEvent], None] | None = None,
        popen: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
        console_popen: Callable[..., subprocess.Popen[Any]] = subprocess.Popen,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.log_path = Path(log_path)
        self.readiness_timeout = max(0.0, float(readiness_timeout))
        self.connect_timeout = max(0.01, float(connect_timeout))
        self.poll_interval = max(0.01, float(poll_interval))
        self.on_output = on_output
        self.on_event = on_event
        self.browser_cancel_event: threading.Event | None = None
        self._popen = popen
        self._console_popen = console_popen
        self._monotonic = monotonic
        self._log = _RotatingLog(
            self.log_path,
            max_bytes=log_max_bytes,
            backup_count=log_backups,
        )
        self._lock = threading.RLock()
        self._lifecycle_lock = threading.RLock()
        self._closed = threading.Event()
        self._process: subprocess.Popen[str] | None = None
        self._stop_pending = False
        self._process_on_event: Callable[[BackendEvent], None] | None = None
        self._console_process: subprocess.Popen[Any] | None = None
        self._reader_thread: threading.Thread | None = None
        self._job: _WindowsJob | None = None
        self._existing_service = False
        self._host = DEFAULT_HOST
        self._port = DEFAULT_PORT
        self._last_error: str | None = None

    @property
    def existing_service(self) -> bool:
        with self._lock:
            return self._existing_service

    @property
    def process(self) -> subprocess.Popen[str] | None:
        with self._lock:
            return self._process

    @property
    def pid(self) -> int | None:
        with self._lock:
            process = self._process
            return process.pid if process is not None and process.poll() is None else None

    @property
    def last_error(self) -> str | None:
        with self._lock:
            return self._last_error

    @property
    def url(self) -> str:
        with self._lock:
            return build_url(self._host, self._port)

    def snapshot(self) -> BackendSnapshot:
        with self._lock:
            host, port = self._host, self._port
            process = self._process
            existing = self._existing_service
        ready = (process is not None or existing) and is_piweb_ready(
            host, port, timeout=self.connect_timeout
        )
        # Recheck attachment after the network call. A concurrent stop or
        # restart must not allow open_web() to use the old address.
        with self._lock:
            alive = (
                process is not None
                and process is self._process
                and process.poll() is None
            )
            existing = (
                existing
                and self._existing_service
                and (host, port) == (self._host, self._port)
            )
            ready = ready and (alive or existing) and not self._closed.is_set()
            error = self._last_error
            pid = process.pid if alive else None
        return BackendSnapshot(
            running=alive or (existing and ready),
            ready=ready,
            existing_service=existing and ready,
            host=host,
            port=port,
            pid=pid,
            url=build_url(host, port),
            last_error=error,
        )

    def is_running(self) -> bool:
        snapshot = self.snapshot()
        return snapshot.running

    def is_ready(
        self,
        host: str | None = None,
        port: int | None = None,
    ) -> bool:
        if host is None and port is None:
            return self.snapshot().ready
        with self._lock:
            target_host = self._host if host is None else host
            target_port = self._port if port is None else port
        return is_piweb_ready(
            target_host,
            target_port,
            timeout=self.connect_timeout,
        )

    def start(
        self,
        runtime: RuntimeInfo | Path | str | Mapping[str, Any],
        entry: Path | str,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        env: Mapping[str, str] | None = None,
        *,
        extra_args: Sequence[str] = (),
    ) -> bool:
        """Start PiWeb directly and wait until the web interface is ready.

        An existing Pi Web listener can be reused but is never considered owned;
        a later :meth:`stop` therefore cannot terminate an unrelated process.
        """

        with self._lifecycle_lock:
            if self._closed.is_set():
                return False
            return self._start(runtime, entry, host, port, env, extra_args=extra_args)

    def _start(
        self,
        runtime: RuntimeInfo | Path | str | Mapping[str, Any],
        entry: Path | str,
        host: str,
        port: int,
        env: Mapping[str, str] | None,
        *,
        extra_args: Sequence[str],
    ) -> bool:
        # Controllers may replace both callbacks for a subsequent launch.
        on_event, on_output = self.on_event, self.on_output
        _validate_target(host, port)
        host = host.strip()
        port = int(port)
        try:
            node_exe = _runtime_node(runtime)
            entry_path = Path(entry)
        except (TypeError, ValueError) as exc:
            return self._fail(on_event, f"运行环境信息无效: {exc}")
        if not node_exe.is_file():
            return self._fail(on_event, f"Node.js 不可用: {node_exe}")
        if not entry_path.is_file():
            return self._fail(on_event, f"PiWeb 入口不存在: {entry_path}")

        with self._lock:
            current = self._process
            same_target = self._host == host and self._port == port
        if (
            current is not None
            and not self._stop_pending
            and current.poll() is None
            and same_target
            and is_piweb_ready(host, port, timeout=self.connect_timeout)
            and current.poll() is None
        ):
            return not self._closed.is_set()

        if current is not None:
            self.stop()

        with self._lock:
            self._host = host
            self._port = port
            self._last_error = None
            self._existing_service = False

        probe = _probe_piweb(host, port, timeout=self.connect_timeout)
        if self._closed.is_set():
            return False
        if probe is False:
            return self._fail(
                on_event,
                f"端口 {port} 已被占用，无法确认是 Pi Web。请核实服务或更换端口后重试。",
            )
        if probe is True:
            with self._lock:
                self._existing_service = True
            self._emit(
                on_event,
                "existing",
                f"已连接现有 PiWeb 服务：{build_url(host, port)}",
            )
            return True

        command = build_backend_command(
            node_exe,
            entry_path,
            host,
            port,
            extra_args,
        )
        process_environment = os.environ.copy()
        if env is not None:
            process_environment.update(
                {str(key): str(value) for key, value in env.items()}
            )
        process_environment["HOST"] = host
        process_environment["PORT"] = str(port)
        process_environment.setdefault("NODE_ENV", "production")
        creationflags = 0
        startupinfo = None
        popen_options: dict[str, Any] = {}
        if os.name == "nt":
            creationflags = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = 0
        else:  # makes the Unix fallback terminate the complete process group
            popen_options["start_new_session"] = True

        try:
            self._log.open()
            self._log.write(
                f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
                f"Starting PiWeb at {build_url(host, port)}\n"
            )
            process = self._popen(
                command,
                cwd=str(_package_working_directory(entry_path)),
                env=process_environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                shell=False,
                creationflags=creationflags,
                startupinfo=startupinfo,
                **popen_options,
            )
        except (OSError, ValueError) as exc:
            self._log.close()
            return self._fail(on_event, f"无法启动 PiWeb 后端: {exc}")

        job: _WindowsJob | None = None
        if os.name == "nt":
            try:
                job = _WindowsJob()
                job.assign(process)
            except OSError as exc:
                if job is not None:
                    job.close()
                job = None
                self._emit(
                    on_event,
                    "warning",
                    "无法将后端加入进程组，退出时将使用兼容方式清理",
                    str(exc),
                )

        reader = threading.Thread(
            target=self._copy_output,
            args=(process, on_output),
            name="piweb-backend-output",
            daemon=True,
        )
        with self._lock:
            self._process = process
            self._process_on_event = on_event
            self._job = job
            self._existing_service = False
            self._reader_thread = reader
        reader.start()
        self._emit(on_event, "starting", "正在启动 PiWeb 后端…", build_url(host, port))

        # A readiness timeout can also be followed by a failed stop. Keep
        # watching the owned handle in that case, even if stdout stays open.
        threading.Thread(
            target=self._watch_exit,
            args=(process,),
            name="piweb-backend-exit",
            daemon=True,
        ).start()
        if self.wait_until_ready(process=process):
            self._emit(on_event, "ready", "PiWeb 服务已就绪", build_url(host, port))
            return True

        return_code = process.poll()
        if return_code is None:
            reason = f"PiWeb 在 {self.readiness_timeout:g} 秒内未就绪"
        else:
            reason = f"PiWeb 后端已退出，代码 {return_code}"
        self.stop()
        return self._fail(on_event, reason)

    def wait_until_ready(
        self,
        *,
        process: subprocess.Popen[str] | None = None,
        timeout: float | None = None,
    ) -> bool:
        """Wait under one monotonic deadline for the configured target."""

        with self._lock:
            host, port = self._host, self._port
            watched = self._process if process is None else process
        budget = self.readiness_timeout if timeout is None else max(0.0, timeout)
        deadline = self._monotonic() + budget
        while True:
            if self._closed.is_set():
                return False
            if watched is not None and watched.poll() is not None:
                return False
            if is_piweb_ready(host, port, timeout=self.connect_timeout):
                return not self._closed.is_set() and (
                    watched is None or watched.poll() is None
                )
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                return False
            self._closed.wait(min(self.poll_interval, remaining))

    def _watch_exit(self, process: subprocess.Popen[str]) -> None:
        returncode = process.wait()
        if self.process is not process:
            return  # A deliberate stop need not wait behind a new start.
        # A delayed exit can finish a failed stop or close. Only the original
        # Popen object may release its job and log, even if the PID is reused.
        with self._lifecycle_lock:
            if self._process is not process:
                return
            requested = self._stop_pending or self._closed.is_set()
            self._stop(timeout=5.0, unexpected_exit=None if requested else returncode)

    def stop(self, *, timeout: float = 5.0) -> None:
        """Stop the owned tree, raising RuntimeError if exit is unconfirmed."""

        with self._lifecycle_lock:
            self._stop(timeout=timeout)

    def _stop(self, *, timeout: float, unexpected_exit: int | None = None) -> None:
        failure = (
            None if unexpected_exit is None else f"PiWeb 后端已退出，代码 {unexpected_exit}"
        )
        # The lifecycle lock serializes ownership changes. Leave the process,
        # reader and log attached until the original handle confirms exit.
        process = self._process
        if process is not None:
            try:
                exited = _stop_owned_process(process, self._job, timeout)
            except (OSError, subprocess.TimeoutExpired):
                exited = False
            if not exited:
                message = "无法确认 PiWeb 后端已退出，请重试停止。"
                with self._lock:
                    self._stop_pending = True
                    self._last_error = message
                raise RuntimeError(message)
        with self._lock:
            self._process = None
            on_event, self._process_on_event = self._process_on_event, None
            job, self._job = self._job, None
            self._existing_service = False
            if failure is not None or self._stop_pending:
                self._last_error = failure
            self._stop_pending = False
        if process is None:
            self._log.close()
            return

        if job is not None:
            job.close()
        reader = self._reader_thread
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=1.0)
        with self._lock:
            self._reader_thread = None
        reason = (
            "stopped" if unexpected_exit is None else f"exited with code {unexpected_exit}"
        )
        # A busy log file must not suppress the terminal service event.
        with suppress(OSError):
            self._log.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] PiWeb {reason}\n")
        with suppress(OSError):
            self._log.close()
        if failure is None:
            self._emit(on_event, "stopped", "PiWeb 服务已停止")
        elif not self._closed.is_set():
            self._emit(on_event, "failed", failure)

    def open_web(self) -> bool:
        target = self.snapshot()
        # Closing can begin while snapshot() is waiting for the HTTP reply.
        if not target.ready or self._closed.is_set():
            return False
        cancel = self.browser_cancel_event
        if cancel is not None and cancel.is_set():
            return False
        return bool(webbrowser.open(target.url, new=2))

    def open_backend_console(self) -> subprocess.Popen[Any]:
        """Open a real PowerShell console that follows the backend log.

        The backend remains the launcher's hidden, owned Node process.  The
        console is an independent read-only viewer, so closing it cannot send
        input or termination signals to the backend.
        """

        with self._lifecycle_lock:
            if self._closed.is_set():
                raise OSError("PiWeb launcher is closed")
            console = self._console_process
            if console is not None and console.poll() is None:
                return console
            console = self._open_backend_console()
            self._console_process = console
            return console

    def _open_backend_console(self) -> subprocess.Popen[Any]:
        if os.name != "nt":  # pragma: no cover - production is Windows
            raise OSError("后台命令行仅支持 Windows")
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_path.touch(exist_ok=True)
        log_path = self.log_path.resolve()
        powershell_exe = _windows_powershell_executable()
        command = build_backend_console_command(powershell_exe)
        environment = os.environ.copy()
        environment[BACKEND_CONSOLE_LOG_ENV] = str(log_path)
        creationflags = (
            getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
        return self._console_popen(
            command,
            cwd=str(log_path.parent),
            env=environment,
            shell=False,
            creationflags=creationflags,
            close_fds=True,
        )

    def open_log(self) -> subprocess.Popen[Any]:
        """Compatibility alias for the former text-file viewer action."""

        return self.open_backend_console()

    def close(self) -> None:
        # Publish cancellation before waiting for a concurrent start. That
        # start owns any late Popen result and cleans it up before releasing
        # the lifecycle lock; no subsequent start may reopen this manager.
        self._closed.set()
        with self._lifecycle_lock:
            try:
                self.stop()
            finally:
                console, self._console_process = self._console_process, None
                if console is not None:
                    _terminate_process_tree(console, 5.0)
                    try:
                        console.wait(timeout=5.0)
                    except (OSError, subprocess.TimeoutExpired):
                        try:
                            console.kill()
                        except OSError:
                            pass

    def __enter__(self) -> BackendManager:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _copy_output(
        self,
        process: subprocess.Popen[str],
        callback: Callable[[str], None] | None,
    ) -> None:
        pipe = process.stdout
        if pipe is None:
            return
        try:
            for line in iter(pipe.readline, ""):
                if not line:
                    break
                # A blocked pipe may outlive stop's bounded join. Drain the
                # current pipe only, never writing into a subsequent session.
                with self._lock:
                    if self._reader_thread is not threading.current_thread():
                        break
                    self._log.write(line)
                if callback is not None:
                    try:
                        callback(line.rstrip("\r\n"))
                    except Exception:
                        # Backend output must never be blocked by presentation
                        # code; callback failures are deliberately isolated.
                        pass
        except (OSError, ValueError):
            pass
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    def _fail(
        self, callback: Callable[[BackendEvent], None] | None, message: str
    ) -> bool:
        with self._lock:
            self._last_error = message
        self._emit(callback, "error", message)
        return False

    @staticmethod
    def _emit(
        callback: Callable[[BackendEvent], None] | None,
        kind: str,
        message: str,
        detail: str | None = None,
    ) -> None:
        if callback is None:
            return
        try:
            callback(BackendEvent(kind, message, detail))
        except Exception:
            pass


def _runtime_node(
    runtime: RuntimeInfo | Path | str | Mapping[str, Any],
) -> Path:
    if isinstance(runtime, (str, os.PathLike)):
        return Path(runtime)
    if isinstance(runtime, Mapping):
        value = (
            runtime.get("node_exe")
            or runtime.get("node_path")
            or runtime.get("node")
        )
    else:
        value = (
            getattr(runtime, "node_exe", None)
            or getattr(runtime, "node_path", None)
            or getattr(runtime, "node", None)
        )
    if value is None:
        raise ValueError("runtime does not contain node_exe")
    return Path(value)


def _package_working_directory(entry: Path) -> Path:
    parent = entry.parent
    # npm packages conventionally put CLI scripts under ``bin``.
    if parent.name.lower() == "bin" and parent.parent.is_dir():
        return parent.parent
    return parent


def _windows_powershell_executable() -> Path:
    """Return Windows' inbox PowerShell executable from the system directory."""

    if os.name != "nt":  # pragma: no cover - production is Windows
        raise OSError("Windows PowerShell is unavailable")
    system_directory: Path | None = None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetSystemDirectoryW.argtypes = (ctypes.c_wchar_p, ctypes.c_uint)
        kernel32.GetSystemDirectoryW.restype = ctypes.c_uint
        buffer = ctypes.create_unicode_buffer(32768)
        length = kernel32.GetSystemDirectoryW(buffer, len(buffer))
        if 0 < length < len(buffer):
            system_directory = Path(buffer.value)
    except (AttributeError, OSError):
        system_directory = None
    candidates: list[Path] = []
    if system_directory is not None:
        candidates.append(
            system_directory
            / "WindowsPowerShell"
            / "v1.0"
            / "powershell.exe"
        )
    system_root = os.environ.get("SystemRoot")
    if system_root:
        candidates.append(
            Path(system_root)
            / "System32"
            / "WindowsPowerShell"
            / "v1.0"
            / "powershell.exe"
        )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("找不到 Windows PowerShell")


def _validate_target(host: str, port: int) -> None:
    if not isinstance(host, str) or not host.strip():
        raise ValueError("host is required")
    if any(character in host for character in "\r\n\0"):
        raise ValueError("host contains invalid characters")
    try:
        numeric_port = int(port)
    except (TypeError, ValueError) as exc:
        raise ValueError("port must be an integer") from exc
    if not 1 <= numeric_port <= 65535:
        raise ValueError("port must be between 1 and 65535")


def _stop_owned_process(
    process: subprocess.Popen[str], job: _WindowsJob | None, timeout: float
) -> bool:
    if process.poll() is not None:
        return True
    if job is not None:
        try:
            job.terminate()
        except OSError:
            _terminate_process_tree(process, timeout)
    else:
        _terminate_process_tree(process, timeout)
    with suppress(subprocess.TimeoutExpired, OSError):
        process.wait(timeout=max(0.1, timeout))
    if process.poll() is None:
        # On Windows kill() requests termination asynchronously. Wait on the
        # same handle, never looking up a possibly recycled PID for this retry.
        with suppress(subprocess.TimeoutExpired, OSError):
            process.kill()
            process.wait(timeout=max(0.1, min(timeout, 1.0)))
    return process.poll() is not None


def _terminate_process_tree(
    process: subprocess.Popen[str],
    timeout: float,
) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            result = subprocess.run(
                [
                    os.path.join(
                        os.environ.get("SystemRoot", r"C:\Windows"),
                        "System32",
                        "taskkill.exe",
                    ),
                    "/PID",
                    str(process.pid),
                    "/T",
                    "/F",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=False,
                check=False,
                timeout=max(1.0, timeout),
                creationflags=creationflags,
            )
            # A nonzero exit (e.g. access denied) need not raise. Fall
            # through to the owned process handle before waiting for exit.
            if result.returncode == 0 or process.poll() is not None:
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:  # pragma: no cover - production is Windows
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=max(0.1, timeout))
            return
        except (OSError, subprocess.TimeoutExpired):
            try:
                os.killpg(process.pid, signal.SIGKILL)
                return
            except OSError:
                pass
    try:
        process.terminate()
        process.wait(timeout=max(0.1, timeout))
    except (OSError, subprocess.TimeoutExpired):
        try:
            process.kill()
        except OSError:
            pass


__all__ = [
    "BACKEND_CONSOLE_LOG_ENV",
    "BackendEvent",
    "BackendManager",
    "BackendSnapshot",
    "build_backend_command",
    "build_backend_console_command",
    "build_url",
    "is_piweb_ready",
    "is_tcp_ready",
    "rotate_log_files",
]
