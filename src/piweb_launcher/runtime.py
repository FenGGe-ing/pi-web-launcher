"""Discovery and safe installation of the launcher runtimes.

The hot path avoids ``npm list`` and skips the Node version subprocess when
previously verified runtime files are unchanged. Changed or legacy cache entries
are probed again before reuse; Git and Bash are checked separately.
"""

from __future__ import annotations

import base64
import contextlib
import ctypes
import hashlib
import json
import ntpath
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from collections import deque
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, replace
from http.client import HTTPException
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any, BinaryIO

from .models import RuntimeInfo


MIN_NODE_VERSION = (22, 19, 0)
NODE_INDEX_URL = "https://nodejs.org/dist/index.json"
NODE_DOWNLOAD_BASES = (
    "https://nodejs.org/dist",
    "https://npmmirror.com/mirrors/node",
)
NODE_METADATA_BASES = NODE_DOWNLOAD_BASES
NODE_EMERGENCY_RELEASE = MappingProxyType({
    "version": "24.18.1",
    "filename": "node-v24.18.1-win-x64.zip",
    # Published by nodejs.org in v24.18.1/SHASUMS256.txt and independently
    # verified against the npmmirror CDN copy on 2026-08-01.
    "sha256": "ec56b84a7551893ab2324ebdfdc4ab974a63b4781162600b68a1293cc3e53765",
})
NODE_TRUSTED_HOSTS = frozenset(
    {
        "nodejs.org",
        "www.nodejs.org",
        "npmmirror.com",
        "cdn.npmmirror.com",
    }
)
GIT_RELEASE_API = "https://api.github.com/repos/git-for-windows/git/releases/latest"
GIT_TRUSTED_HOSTS = frozenset(
    {
        "api.github.com",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "mirrors.huaweicloud.com",
        "registry.npmmirror.com",
        "npmmirror.com",
        "cdn.npmmirror.com",
    }
)
GIT_EMERGENCY_RELEASE = MappingProxyType({
    "tag": "v2.55.0.windows.3",
    "version": "2.55.0.3",
    "filename": "PortableGit-2.55.0.3-64-bit.7z.exe",
    # GitHub's official release API exposes this digest on the asset.
    "sha256": "ab00566336b5472120f9a52d34f2e79c5406535792acb0548001ffd0bd090e5d",
})
EXPECTED_SIGNER_COMMON_NAMES = {
    "Node.js": frozenset({"OpenJS Foundation"}),
    "PortableGit": frozenset({"Johannes Schindelin"}),
    "Git": frozenset({"Johannes Schindelin"}),
}

_VERSION_RE = re.compile(r"^[vV]?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")
_NODE_ZIP_RE = re.compile(r"^node-v\d+\.\d+\.\d+-win-x64\.zip$")
_GIT_PORTABLE_RE = re.compile(
    r"^PortableGit-(?P<version>\d+\.\d+\.\d+(?:\.\d+)?)-64-bit\.7z\.exe$",
    re.IGNORECASE,
)
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ENV_VAR_RE = re.compile(r"%([^%]+)%")


class RuntimeErrorBase(RuntimeError):
    """Base class for actionable runtime failures."""


class RuntimeUnavailableError(RuntimeErrorBase):
    """A required runtime could not be discovered or installed."""


class RuntimeCancelledError(RuntimeErrorBase):
    """Runtime preparation was cancelled by the launcher."""


class RuntimeDownloadError(RuntimeErrorBase):
    """A runtime download failed or exceeded its safety limits."""


class RuntimeSecurityError(RuntimeErrorBase):
    """Downloaded data failed an integrity or trust check."""


class _SlowDownloadError(RuntimeDownloadError):
    """The current source is too slow and should be abandoned."""


@dataclass(frozen=True, slots=True)
class DownloadArtifact:
    """A verified-by-hash artifact with one or more equivalent sources."""

    version: str
    filename: str
    urls: tuple[str, ...]
    sha256: str
    trusted_hosts: frozenset[str]
    kind: str


class _TrustedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, trusted_hosts: frozenset[str]) -> None:
        super().__init__()
        self._trusted_hosts = trusted_hosts

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: BinaryIO,
        code: int,
        msg: str,
        headers: Mapping[str, str],
        newurl: str,
    ) -> urllib.request.Request | None:
        _validate_https_url(newurl, self._trusted_hosts)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _validate_https_url(url: str, trusted_hosts: frozenset[str]) -> None:
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if (
        parsed.scheme.lower() != "https"
        or not host
        or host not in trusted_hosts
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
    ):
        raise RuntimeSecurityError(f"拒绝不受信任的下载地址：{url}")


def _cancel_is_set(cancel_event: Any | None) -> bool:
    checker = getattr(cancel_event, "is_set", None)
    return bool(checker()) if callable(checker) else False


def _raise_if_cancelled(cancel_event: Any | None) -> None:
    if _cancel_is_set(cancel_event):
        raise RuntimeCancelledError("运行时准备已取消")


def _read_response_chunk(response: Any, amount: int) -> bytes:
    """Read at most one transport chunk when the response supports it.

    ``HTTPResponse.read(size)`` may wait while a slow peer drips bytes until
    ``size`` is filled. ``read1`` performs at most one underlying read, which
    lets the caller re-check cancellation, ETA, and hard deadlines promptly.
    Test doubles and alternate openers can continue exposing only ``read``.
    """

    read_once = getattr(response, "read1", None)
    reader = read_once if callable(read_once) else response.read
    try:
        chunk = reader(amount)
    except HTTPException as exc:
        raise RuntimeDownloadError(f"下载响应读取失败：{exc}") from exc
    if not isinstance(chunk, bytes):
        raise RuntimeDownloadError("下载服务器返回了非字节数据")
    return chunk


def _version_tuple(value: str | None) -> tuple[int, int, int] | None:
    if not value:
        return None
    match = _VERSION_RE.fullmatch(value.strip())
    if not match:
        return None
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def _display_version(value: str) -> str:
    value = value.strip()
    return value[1:] if value[:1].lower() == "v" else value


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(parent.resolve(strict=False))
        return True
    except (OSError, ValueError):
        return False


def _win_verify_trust(path: Path) -> bool:
    """Perform an offline Authenticode trust check through WinVerifyTrust."""

    if os.name != "nt":
        return False

    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class WINTRUST_FILE_INFO(ctypes.Structure):
        _fields_ = [
            ("cbStruct", wintypes.DWORD),
            ("pcwszFilePath", wintypes.LPCWSTR),
            ("hFile", wintypes.HANDLE),
            ("pgKnownSubject", ctypes.c_void_p),
        ]

    class WINTRUST_DATA(ctypes.Structure):
        _fields_ = [
            ("cbStruct", wintypes.DWORD),
            ("pPolicyCallbackData", ctypes.c_void_p),
            ("pSIPClientData", ctypes.c_void_p),
            ("dwUIChoice", wintypes.DWORD),
            ("fdwRevocationChecks", wintypes.DWORD),
            ("dwUnionChoice", wintypes.DWORD),
            ("pFile", ctypes.POINTER(WINTRUST_FILE_INFO)),
            ("dwStateAction", wintypes.DWORD),
            ("hWVTStateData", wintypes.HANDLE),
            ("pwszURLReference", wintypes.LPCWSTR),
            ("dwProvFlags", wintypes.DWORD),
            ("dwUIContext", wintypes.DWORD),
            ("pSignatureSettings", ctypes.c_void_p),
        ]

    action = GUID(
        0x00AAC56B,
        0xCD44,
        0x11D0,
        (ctypes.c_ubyte * 8)(0x8C, 0xC2, 0x00, 0xC0, 0x4F, 0xC2, 0x95, 0xEE),
    )
    file_info = WINTRUST_FILE_INFO(
        ctypes.sizeof(WINTRUST_FILE_INFO), str(path), None, None
    )
    trust_data = WINTRUST_DATA(
        ctypes.sizeof(WINTRUST_DATA),
        None,
        None,
        2,  # WTD_UI_NONE
        0,  # WTD_REVOKE_NONE
        1,  # WTD_CHOICE_FILE
        ctypes.pointer(file_info),
        0,  # WTD_STATEACTION_IGNORE
        None,
        None,
        0x1000,  # WTD_CACHE_ONLY_URL_RETRIEVAL
        0,
        None,
    )
    win_verify_trust = ctypes.windll.wintrust.WinVerifyTrust
    win_verify_trust.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(GUID),
        ctypes.POINTER(WINTRUST_DATA),
    ]
    win_verify_trust.restype = ctypes.c_long
    return win_verify_trust(None, ctypes.byref(action), ctypes.byref(trust_data)) == 0


class RuntimeManager:
    """Resolve and, when necessary, safely install Node.js and PortableGit."""

    def __init__(
        self,
        launcher_dir: str | os.PathLike[str] | None = None,
        *,
        local_app_data: str | os.PathLike[str] | None = None,
        app_data: str | os.PathLike[str] | None = None,
        state: MutableMapping[str, Any] | Any | None = None,
        state_saver: Callable[[Any], None] | None = None,
        environ: MutableMapping[str, str] | None = None,
        run_command: Callable[..., Any] | None = None,
        which: Callable[[str], str | None] | None = None,
        urlopen: Callable[..., Any] | None = None,
        status_callback: Callable[[str], None] | None = None,
        cancel_event: Any | None = None,
        signature_verifier: Callable[[Path], bool] | None = None,
        require_signatures: bool | None = None,
        read_user_path: Callable[[], str] | None = None,
        write_user_path: Callable[[str], None] | None = None,
        broadcast_environment: Callable[[], None] | None = None,
        portable_git_resolver: Callable[[], DownloadArtifact] | None = None,
        node_download_bases: Sequence[str] = NODE_DOWNLOAD_BASES,
        node_metadata_bases: Sequence[str] = NODE_METADATA_BASES,
        metadata_timeout: float = 10.0,
        download_timeout: float = 10.0,
        download_window: float = 3.0,
        download_eta_limit: float = 90.0,
        download_known_timeout: float = 120.0,
        download_unknown_timeout: float = 90.0,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self.environ = environ if environ is not None else os.environ
        self.launcher_dir = Path(launcher_dir or Path.cwd()).resolve(strict=False)
        local = (
            Path(local_app_data)
            if local_app_data is not None
            else Path(self.environ.get("LOCALAPPDATA", self.launcher_dir))
        )
        roaming = (
            Path(app_data)
            if app_data is not None
            else Path(self.environ.get("APPDATA", local / "Roaming"))
        )
        self.local_app_data = local.resolve(strict=False)
        self.app_data = roaming.resolve(strict=False)
        self.data_root = self.local_app_data / "PiWebLauncher"
        self.managed_node_root = self.local_app_data / "Programs" / "NodeJS"
        self.managed_git_root = self.data_root / "runtime" / "PortableGit"
        self.state: Any = state if state is not None else {}
        self._state_saver = state_saver
        self._run = run_command or subprocess.run
        self._which = which or shutil.which
        self._urlopen = urlopen
        self._status_callback = status_callback
        self._cancel_event = cancel_event
        self._signature_verifier = signature_verifier
        self.require_signatures = (
            os.name == "nt" if require_signatures is None else require_signatures
        )
        self._read_user_path = read_user_path or self._read_hkcu_path
        self._write_user_path = write_user_path or self._write_hkcu_path
        self._broadcast_environment = (
            broadcast_environment or self._broadcast_environment_change
        )
        self._portable_git_resolver = portable_git_resolver
        self.node_download_bases = tuple(base.rstrip("/") for base in node_download_bases)
        self.node_metadata_bases = tuple(
            base.rstrip("/") for base in node_metadata_bases
        )
        self.metadata_timeout = metadata_timeout
        self.download_timeout = download_timeout
        self.download_window = download_window
        self.download_eta_limit = download_eta_limit
        self.download_known_timeout = download_known_timeout
        self.download_unknown_timeout = download_unknown_timeout
        self._monotonic = monotonic or time.monotonic

    @property
    def npm_global_prefix(self) -> Path:
        cached = self._cache_get("npm_prefix")
        if isinstance(cached, str):
            candidate = Path(cached)
            if candidate.is_absolute():
                return candidate
        return self.app_data / "npm"

    def resolve_node(self) -> RuntimeInfo:
        """Return a complete compatible Node toolchain, or an empty Node result."""

        self._check_cancelled()
        warnings: list[str] = []
        cached = self._cached_node()
        if cached is not None:
            return cached

        path_candidate = self._which_first("node.exe", "node")
        if path_candidate is not None:
            info = self._probe_node(path_candidate, managed=None)
            if info is not None:
                self._remember_node(info)
                return info
            version = self._probe_version(path_candidate, ("--version",), "node")
            if version:
                warnings.append(
                    f"PATH 中的 Node.js {version} 低于最低要求 22.19.0；"
                    "PiWeb 将使用自己的兼容版本。"
                )

        managed_exe = self.managed_node_root / "node.exe"
        if managed_exe != path_candidate:
            info = self._probe_node(managed_exe, managed=True)
            if info is not None:
                info = replace(info, warnings=tuple(warnings) + info.warnings)
                self._remember_node(info)
                return info

        return RuntimeInfo(npm_prefix=self.npm_global_prefix, warnings=tuple(warnings))

    def ensure_node(
        self, status_cb: Callable[[str], None] | None = None
    ) -> RuntimeInfo:
        self._check_cancelled()
        info = self.resolve_node()
        if info.node_exe is None:
            return self.install_node_for_user(status_cb)
        if info.node_managed:
            return self._ensure_managed_node_path(info)
        return info

    def _ensure_managed_node_path(self, info: RuntimeInfo) -> RuntimeInfo:
        # Child processes get a private PATH even if HKCU is read-only.
        assert info.node_exe is not None
        self._check_cancelled()
        try:
            changed = self.ensure_user_path(
                (info.node_exe.parent, info.npm_prefix or self.npm_global_prefix)
            )
        except OSError as exc:
            warning = f"Node.js 已安装，但无法更新当前用户 PATH：{exc}"
            return replace(info, warnings=(*info.warnings, warning))
        return replace(info, path_changed=True) if changed else info

    def install_node_for_user(
        self, status_cb: Callable[[str], None] | None = None
    ) -> RuntimeInfo:
        """Install the latest Windows x64 LTS ZIP without elevation."""

        self._check_cancelled()
        emit = status_cb or self._status_callback
        self._emit(emit, "正在查找最新的 Node.js LTS…")
        artifact = self._resolve_node_artifact()
        self._check_cancelled()
        self._emit(emit, f"正在下载 Node.js {artifact.version}…")

        self.managed_node_root.parent.mkdir(parents=True, exist_ok=True)
        stage = Path(
            tempfile.mkdtemp(
                prefix=".NodeJS-staging-", dir=str(self.managed_node_root.parent)
            )
        )
        archive = stage / artifact.filename
        try:
            self._download_artifact(artifact, archive, emit)
            self._check_cancelled()
            extract_root = stage / "extracted"
            self._safe_extract_zip(archive, extract_root, self._cancel_event)
            self._check_cancelled()
            source = (
                extract_root / f"node-v{artifact.version}-win-x64"
                if not artifact.version.startswith("v")
                else extract_root / f"node-{artifact.version}-win-x64"
            )
            if not source.is_dir():
                roots = [item for item in extract_root.iterdir() if item.is_dir()]
                if len(roots) != 1:
                    raise RuntimeSecurityError("Node.js 压缩包目录结构不符合预期")
                source = roots[0]

            # PowerShell otherwise prefers the unsigned .ps1 shims on many systems.
            for shim in ("npm.ps1", "npx.ps1"):
                with contextlib.suppress(FileNotFoundError):
                    (source / shim).unlink()

            staged_info = self._probe_node(
                source / "node.exe", managed=True, expected=artifact.version
            )
            if staged_info is None:
                raise RuntimeSecurityError("Node.js 解压后验证失败")
            self._verify_signature(source / "node.exe", "Node.js")
            self._check_cancelled()
            self._emit(emit, "正在部署 Node.js 到当前用户目录…")
            self._deploy_directory(
                source, self.managed_node_root, self._cancel_event
            )
            self._check_cancelled()
        finally:
            shutil.rmtree(stage, ignore_errors=True)

        self._check_cancelled()
        info = self._probe_node(
            self.managed_node_root / "node.exe",
            managed=True,
            expected=artifact.version,
        )
        if info is None:
            raise RuntimeUnavailableError("Node.js 部署完成后无法运行")

        self._check_cancelled()
        prefix = self.npm_global_prefix
        prefix.mkdir(parents=True, exist_ok=True)
        info = self._ensure_managed_node_path(replace(info, npm_prefix=prefix))
        self._check_cancelled()
        self._remember_node(info)
        self._emit(
            emit,
            "Node.js 已可供当前用户使用；已打开的终端需要关闭后重新打开。",
        )
        return info

    def resolve_git(self) -> RuntimeInfo:
        self._check_cancelled()
        cached = self._cached_git()
        if cached is not None:
            return cached

        git_path = self._which_first("git.exe", "git")
        if git_path is not None:
            bash = self._find_paired_bash(git_path)
            info = self._probe_git(git_path, bash, managed=None)
            if info is not None:
                self._remember_git(info)
                return info

        managed_git = self.managed_git_root / "cmd" / "git.exe"
        managed_bash = self.managed_git_root / "bin" / "bash.exe"
        info = self._probe_git(managed_git, managed_bash, managed=True)
        if info is not None:
            self._remember_git(info)
            return info
        return RuntimeInfo()

    def ensure_git(
        self, status_cb: Callable[[str], None] | None = None
    ) -> RuntimeInfo:
        self._check_cancelled()
        info = self.resolve_git()
        return info if info.git_exe is not None else self.install_portable_git(status_cb)

    def install_portable_git(
        self, status_cb: Callable[[str], None] | None = None
    ) -> RuntimeInfo:
        """Download, authenticate, stage and atomically deploy PortableGit."""

        self._check_cancelled()
        emit = status_cb or self._status_callback
        self._emit(emit, "正在查找最新的 PortableGit…")
        artifact = (
            self._portable_git_resolver()
            if self._portable_git_resolver is not None
            else self._resolve_portable_git_artifact()
        )
        self._check_cancelled()
        if artifact.kind != "self-extracting-7z":
            raise RuntimeSecurityError(f"不支持的 PortableGit 格式：{artifact.kind}")

        self.managed_git_root.parent.mkdir(parents=True, exist_ok=True)
        stage = Path(
            tempfile.mkdtemp(
                prefix=".PortableGit-staging-", dir=str(self.managed_git_root.parent)
            )
        )
        archive = stage / artifact.filename
        extracted = stage / "extracted"
        try:
            self._emit(emit, f"正在下载 PortableGit {artifact.version}…")
            self._download_artifact(artifact, archive, emit)
            self._check_cancelled()
            self._verify_signature(archive, "PortableGit")
            self._check_cancelled()
            extracted.mkdir()
            self._emit(emit, "正在安全解压 PortableGit…")
            result = self._run_portable_git_extractor(
                [str(archive), "-y", "-gm2", f"-o{extracted}"], timeout=240
            )
            self._check_cancelled()
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip()
                raise RuntimeUnavailableError(
                    f"PortableGit 解压失败（{result.returncode}）"
                    + (f"：{detail[-500:]}" if detail else "")
                )

            # Current Git for Windows SFX packages ignore the requested -o path
            # and unpack beside the archive into a directory named PortableGit.
            # Older packages and test doubles may still honor -o, so accept both
            # exact, trusted layouts instead of recursively guessing a root.
            extracted_roots = (extracted, stage / "PortableGit")
            extracted_root = next(
                (
                    root
                    for root in extracted_roots
                    if (root / "cmd" / "git.exe").is_file()
                    and (root / "bin" / "bash.exe").is_file()
                ),
                None,
            )
            if extracted_root is None:
                checked = "、".join(str(root) for root in extracted_roots)
                raise RuntimeSecurityError(
                    f"PortableGit 解压后目录结构无效；已检查：{checked}"
                )

            staged, probe_error = self._probe_git_detailed(
                extracted_root / "cmd" / "git.exe",
                extracted_root / "bin" / "bash.exe",
                managed=True,
                expected=artifact.version,
                timeout=20,
                attempts=2,
            )
            if staged is None:
                raise RuntimeSecurityError(
                    "PortableGit 解压后验证失败"
                    + (f"：{probe_error}" if probe_error else "")
                )
            self._verify_signature(extracted_root / "cmd" / "git.exe", "Git")
            self._check_cancelled()
            self._emit(emit, "正在部署 PortableGit…")
            self._deploy_directory(
                extracted_root, self.managed_git_root, self._cancel_event
            )
            self._check_cancelled()
        finally:
            shutil.rmtree(stage, ignore_errors=True)

        self._check_cancelled()
        info = self._probe_git(
            self.managed_git_root / "cmd" / "git.exe",
            self.managed_git_root / "bin" / "bash.exe",
            managed=True,
        )
        if info is None:
            raise RuntimeUnavailableError("PortableGit 部署完成后无法运行")
        self._check_cancelled()
        self._remember_git(info)
        return info

    def ensure_runtime(
        self, status_cb: Callable[[str], None] | None = None
    ) -> RuntimeInfo:
        self._check_cancelled()
        node = self.ensure_node(status_cb)
        self._check_cancelled()
        git = self.ensure_git(status_cb)
        self._check_cancelled()
        return RuntimeInfo(
            node_exe=node.node_exe,
            npm_cmd=node.npm_cmd,
            npx_cmd=node.npx_cmd,
            npm_prefix=node.npm_prefix,
            node_version=node.node_version,
            git_exe=git.git_exe,
            bash_exe=git.bash_exe,
            git_version=git.git_version,
            node_managed=node.node_managed,
            git_managed=git.git_managed,
            path_changed=node.path_changed,
            warnings=node.warnings + git.warnings,
        )

    def ensure_user_path(self, additions: Sequence[str | os.PathLike[str]]) -> bool:
        """Prepend unique entries to HKCU Path and this process' PATH."""

        self._check_cancelled()
        requested = [str(Path(item)) for item in additions if str(item).strip()]
        if not requested:
            return False
        raw_user_path = self._read_user_path() or ""
        user_parts = [part.strip() for part in raw_user_path.split(";") if part.strip()]
        merged: list[str] = []
        seen: set[str] = set()
        for part in requested + user_parts:
            key = self._normalise_path_entry(part)
            if key and key not in seen:
                seen.add(key)
                merged.append(part)
        new_user_path = ";".join(merged)
        changed = new_user_path != raw_user_path
        if changed:
            self._check_cancelled()
            self._write_user_path(new_user_path)
            self._broadcast_environment()

        process_parts = [
            part.strip()
            for part in self.environ.get("PATH", "").split(os.pathsep)
            if part.strip()
        ]
        process_merged: list[str] = []
        process_seen: set[str] = set()
        for part in requested + process_parts:
            key = self._normalise_path_entry(part)
            if key and key not in process_seen:
                process_seen.add(key)
                process_merged.append(part)
        self.environ["PATH"] = os.pathsep.join(process_merged)
        return changed

    def environment_for(self, info: RuntimeInfo) -> dict[str, str]:
        """Return an isolated process environment for PiWeb child processes."""

        env = dict(self.environ)
        prepend: list[str] = []
        if info.node_exe is not None:
            prepend.append(str(info.node_exe.parent))
        if info.npm_prefix is not None:
            prepend.append(str(info.npm_prefix))
            env["NPM_CONFIG_PREFIX"] = str(info.npm_prefix)
        if info.git_exe is not None:
            prepend.append(str(info.git_exe.parent))
        if info.bash_exe is not None:
            prepend.append(str(info.bash_exe.parent))
        existing = env.get("PATH", "")
        env["PATH"] = os.pathsep.join(prepend + ([existing] if existing else []))
        return env

    def _cached_node(self) -> RuntimeInfo | None:
        executable = self._cached_path("node_exe")
        version = self._cache_get("node_version")
        npm_cmd = self._cached_path("npm_cmd")
        npx_cmd = self._cached_path("npx_cmd")
        parsed = _version_tuple(version if isinstance(version, str) else None)
        if (
            executable is None
            or npm_cmd is None
            or npx_cmd is None
            or parsed is None
            or parsed < MIN_NODE_VERSION
        ):
            return None
        managed = _is_relative_to(executable, self.managed_node_root)
        fingerprint = self._node_toolchain_fingerprint(executable, npm_cmd, npx_cmd)
        if fingerprint is None or fingerprint != self._cache_get("node_fingerprint"):
            info = self._probe_node(executable, managed=managed)
            if info is not None:
                self._remember_node(info)
            return info
        return RuntimeInfo(
            node_exe=executable,
            npm_cmd=npm_cmd,
            npx_cmd=npx_cmd,
            npm_prefix=self.npm_global_prefix,
            node_version=_display_version(str(version)),
            node_managed=managed,
        )

    def _cached_git(self) -> RuntimeInfo | None:
        git_exe = self._cached_path("git_exe")
        bash_exe = self._cached_path("bash_exe")
        if git_exe is None or bash_exe is None:
            return None
        return self._probe_git(
            git_exe,
            bash_exe,
            managed=_is_relative_to(git_exe, self.managed_git_root),
        )

    def _probe_node(
        self,
        executable: Path,
        *,
        managed: bool | None,
        expected: str | None = None,
    ) -> RuntimeInfo | None:
        if not executable.is_file():
            return None
        root = executable.parent
        npm_cmd = root / "npm.cmd"
        npx_cmd = root / "npx.cmd"
        if not npm_cmd.is_file():
            npm_path = self._which_first("npm.cmd", "npm")
            if npm_path is not None:
                npm_cmd = npm_path
        if not npx_cmd.is_file():
            npx_path = self._which_first("npx.cmd", "npx")
            if npx_path is not None:
                npx_cmd = npx_path
        if not npm_cmd.is_file() or not npx_cmd.is_file():
            return None
        version = self._probe_version(executable, ("--version",), "node")
        parsed = _version_tuple(version)
        expected_parsed = _version_tuple(expected)
        if (
            parsed is None
            or parsed < MIN_NODE_VERSION
            or (expected_parsed is not None and parsed != expected_parsed)
        ):
            return None
        is_managed = (
            _is_relative_to(executable, self.managed_node_root)
            if managed is None
            else managed
        )
        return RuntimeInfo(
            node_exe=executable.resolve(strict=False),
            npm_cmd=npm_cmd.resolve(strict=False),
            npx_cmd=npx_cmd.resolve(strict=False),
            npm_prefix=self.npm_global_prefix,
            node_version=_display_version(version or ""),
            node_managed=is_managed,
        )

    def _probe_git(
        self,
        executable: Path,
        bash: Path | None,
        *,
        managed: bool | None,
        expected: str | None = None,
    ) -> RuntimeInfo | None:
        info, _ = self._probe_git_detailed(
            executable,
            bash,
            managed=managed,
            expected=expected,
        )
        return info

    def _probe_git_detailed(
        self,
        executable: Path,
        bash: Path | None,
        *,
        managed: bool | None,
        expected: str | None = None,
        timeout: float = 8,
        attempts: int = 1,
    ) -> tuple[RuntimeInfo | None, str | None]:
        if not executable.is_file():
            return None, f"Git 可执行文件不存在：{executable}"
        if bash is None or not bash.is_file():
            return None, f"Git Bash 可执行文件不存在：{bash or '未找到'}"

        version_output: str | None = None
        probe_error: str | None = None
        total_attempts = max(1, int(attempts))
        for attempt in range(total_attempts):
            version_output, probe_error = self._probe_version_detailed(
                executable,
                ("--version",),
                "Git",
                prefix="git version ",
                timeout=timeout,
            )
            if version_output is not None:
                break
            self._check_cancelled()
            if attempt + 1 < total_attempts:
                continue
        if version_output is None:
            return None, probe_error or "Git 版本检测失败"
        if expected:
            actual_tuple = _version_tuple(version_output)
            expected_match = re.search(r"\d+\.\d+\.\d+", expected)
            expected_tuple = (
                _version_tuple(expected_match.group(0)) if expected_match else None
            )
            if expected_tuple is not None and actual_tuple != expected_tuple:
                return (
                    None,
                    f"Git 版本不匹配：期望 {expected_match.group(0)}，"
                    f"实际 {version_output}",
                )
        is_managed = (
            _is_relative_to(executable, self.managed_git_root)
            if managed is None
            else managed
        )
        return (
            RuntimeInfo(
                git_exe=executable.resolve(strict=False),
                bash_exe=bash.resolve(strict=False),
                git_version=_display_version(version_output),
                git_managed=is_managed,
            ),
            None,
        )

    def _probe_version(
        self,
        executable: Path,
        args: Sequence[str],
        label: str,
        *,
        prefix: str = "",
    ) -> str | None:
        version, _ = self._probe_version_detailed(
            executable,
            args,
            label,
            prefix=prefix,
            timeout=8,
        )
        return version

    def _probe_version_detailed(
        self,
        executable: Path,
        args: Sequence[str],
        label: str,
        *,
        prefix: str = "",
        timeout: float,
    ) -> tuple[str | None, str | None]:
        try:
            result = self._run_process([str(executable), *args], timeout=timeout)
        except subprocess.TimeoutExpired:
            return None, f"{label} 版本检测超过 {timeout:g} 秒"
        except OSError as exc:
            return None, f"无法启动 {label}：{exc}"
        except subprocess.SubprocessError as exc:
            return None, f"{label} 版本检测失败：{exc}"
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            if len(detail) > 500:
                detail = detail[-500:]
            return (
                None,
                f"{label} 版本检测退出码 {result.returncode}"
                + (f"：{detail}" if detail else ""),
            )
        output = (result.stdout or "").strip().splitlines()
        if not output:
            return None, f"{label} 版本检测没有输出"
        value = output[0].strip()
        if prefix:
            if not value.lower().startswith(prefix.lower()):
                return None, f"{label} 版本输出格式异常：{value[:200]}"
            value = value[len(prefix) :].strip()
        match = re.search(r"[vV]?\d+\.\d+\.\d+(?:\.\d+)?", value)
        if not match:
            return None, f"{label} 版本输出无法解析：{value[:200]}"
        return match.group(0), None

    def _run_process(self, args: Sequence[str], *, timeout: float) -> Any:
        self._check_cancelled()
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout,
            "check": False,
            "shell": False,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        result = self._run(list(args), **kwargs)
        self._check_cancelled()
        return result

    def _run_portable_git_extractor(
        self, args: Sequence[str], *, timeout: float
    ) -> Any:
        """Run the SFX while allowing shutdown to kill its whole process tree."""

        self._check_cancelled()
        if self._cancel_event is None:
            return self._run_process(args, timeout=timeout)

        kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "shell": False,
        }
        if os.name == "nt":
            kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
        else:
            kwargs["start_new_session"] = True

        process = subprocess.Popen(list(args), **kwargs)
        started = time.monotonic()
        while True:
            if self._cancel_requested():
                self._terminate_process_tree(process)
                with contextlib.suppress(Exception):
                    process.communicate(timeout=5)
                raise RuntimeCancelledError("运行时准备已取消")
            elapsed = time.monotonic() - started
            if elapsed >= timeout:
                self._terminate_process_tree(process)
                with contextlib.suppress(Exception):
                    process.communicate(timeout=5)
                raise subprocess.TimeoutExpired(list(args), timeout)
            try:
                stdout, stderr = process.communicate(
                    timeout=min(0.1, max(0.01, timeout - elapsed))
                )
            except subprocess.TimeoutExpired:
                continue
            self._check_cancelled()
            return subprocess.CompletedProcess(
                list(args), process.returncode, stdout, stderr
            )

    def _terminate_process_tree(self, process: Any) -> None:
        if process.poll() is not None:
            return
        if os.name == "nt":
            system_root = self.environ.get("SystemRoot", r"C:\Windows")
            taskkill = Path(system_root) / "System32" / "taskkill.exe"
            try:
                subprocess.run(
                    [str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.SubprocessError):
                pass
        else:
            try:
                import signal

                os.killpg(os.getpgid(process.pid), signal.SIGTERM)
            except (OSError, ProcessLookupError):
                pass
        if process.poll() is None:
            with contextlib.suppress(OSError):
                process.kill()

    def _cancel_requested(self) -> bool:
        return _cancel_is_set(self._cancel_event)

    def _check_cancelled(self) -> None:
        if self._cancel_requested():
            raise RuntimeCancelledError("运行时准备已取消")

    def _which_first(self, *names: str) -> Path | None:
        for name in names:
            candidate = self._which(name)
            if candidate:
                path = Path(candidate)
                if path.is_file():
                    return path.resolve(strict=False)
        return None

    def _find_paired_bash(self, git_exe: Path) -> Path | None:
        candidates = [
            git_exe.parent / "bash.exe",
            git_exe.parent.parent / "bin" / "bash.exe",
            git_exe.parent.parent / "usr" / "bin" / "bash.exe",
        ]
        for candidate in candidates:
            if candidate.is_file():
                return candidate.resolve(strict=False)
        # Do not pair Git with an unrelated WSL/Cygwin bash found elsewhere
        # on PATH.  PiWeb needs the Bash shipped by the same Git for Windows
        # installation so its Unix tools and runtime paths agree.
        return None

    def _resolve_node_artifact(self) -> DownloadArtifact:
        self._check_cancelled()
        version: str | None = None
        for base in self.node_metadata_bases:
            self._check_cancelled()
            index_url = f"{base}/index.json"
            try:
                raw = self._request_bytes(
                    index_url,
                    trusted_hosts=NODE_TRUSTED_HOSTS,
                    max_bytes=2 * 1024 * 1024,
                    timeout=self.metadata_timeout,
                )
                version = self._node_version_from_index(raw)
                break
            except (
                OSError,
                urllib.error.URLError,
                RuntimeDownloadError,
                RuntimeUnavailableError,
            ):
                continue
        if version is None:
            return self._emergency_node_artifact()

        filename = f"node-v{version}-win-x64.zip"
        if not _NODE_ZIP_RE.fullmatch(filename):
            raise RuntimeSecurityError("Node.js 返回了异常版本号")

        digest = ""
        for base in self.node_metadata_bases:
            self._check_cancelled()
            checksum_url = f"{base}/v{version}/SHASUMS256.txt"
            try:
                checksums = self._request_bytes(
                    checksum_url,
                    trusted_hosts=NODE_TRUSTED_HOSTS,
                    max_bytes=256 * 1024,
                    timeout=self.metadata_timeout,
                )
            except (
                OSError,
                urllib.error.URLError,
                RuntimeDownloadError,
                RuntimeUnavailableError,
            ):
                continue
            try:
                digest = self._checksum_for(checksums, filename)
            except RuntimeSecurityError:
                # A malformed checksum document is not authoritative.  Try the
                # next allow-listed metadata source before using the pinned list.
                continue
            break

        if not digest:
            emergency = self._emergency_node_artifact()
            if emergency.version != version:
                return emergency
            digest = emergency.sha256
        return self._node_artifact(version, filename, digest)

    @staticmethod
    def _node_version_from_index(raw: bytes) -> str:
        try:
            releases = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeDownloadError("Node.js 版本索引不是有效 JSON") from exc
        candidates: list[tuple[tuple[int, int, int], str]] = []
        if not isinstance(releases, list):
            raise RuntimeDownloadError("Node.js 版本索引格式错误")
        for item in releases:
            if not isinstance(item, Mapping) or not item.get("lts"):
                continue
            version = item.get("version")
            files = item.get("files")
            parsed = _version_tuple(version if isinstance(version, str) else None)
            if (
                parsed is not None
                and parsed >= MIN_NODE_VERSION
                and isinstance(files, list)
                and "win-x64-zip" in files
            ):
                candidates.append((parsed, _display_version(str(version))))
        if not candidates:
            raise RuntimeUnavailableError("没有找到兼容的 Windows x64 Node.js LTS")
        _, version = max(candidates)
        return version

    def _node_artifact(
        self, version: str, filename: str, digest: str
    ) -> DownloadArtifact:
        urls = tuple(f"{base}/v{version}/{filename}" for base in self.node_download_bases)
        for url in urls:
            _validate_https_url(url, NODE_TRUSTED_HOSTS)
        return DownloadArtifact(
            version=version,
            filename=filename,
            urls=urls,
            sha256=digest,
            trusted_hosts=NODE_TRUSTED_HOSTS,
            kind="zip",
        )

    def _emergency_node_artifact(self) -> DownloadArtifact:
        version = NODE_EMERGENCY_RELEASE["version"]
        filename = NODE_EMERGENCY_RELEASE["filename"]
        digest = NODE_EMERGENCY_RELEASE["sha256"]
        if (
            not _NODE_ZIP_RE.fullmatch(filename)
            or not _SHA256_RE.fullmatch(digest)
            or _version_tuple(version) is None
            or _version_tuple(version) < MIN_NODE_VERSION
        ):
            raise RuntimeSecurityError("内置 Node.js 应急清单无效")
        return self._node_artifact(version, filename, digest)

    def _resolve_portable_git_artifact(self) -> DownloadArtifact:
        self._check_cancelled()
        try:
            raw = self._request_bytes(
                GIT_RELEASE_API,
                trusted_hosts=GIT_TRUSTED_HOSTS,
                max_bytes=4 * 1024 * 1024,
                timeout=self.metadata_timeout,
                headers={"Accept": "application/vnd.github+json"},
            )
        except (
            OSError,
            urllib.error.URLError,
            RuntimeDownloadError,
            RuntimeUnavailableError,
        ):
            return self._emergency_portable_git_artifact()
        try:
            release = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._emergency_portable_git_artifact()
        if not isinstance(release, Mapping) or release.get("draft") or release.get(
            "prerelease"
        ):
            return self._emergency_portable_git_artifact()
        assets = release.get("assets")
        tag = release.get("tag_name")
        if not isinstance(assets, list) or not isinstance(tag, str):
            return self._emergency_portable_git_artifact()

        selected: Mapping[str, Any] | None = None
        for item in assets:
            self._check_cancelled()
            if isinstance(item, Mapping) and isinstance(item.get("name"), str):
                if _GIT_PORTABLE_RE.fullmatch(str(item["name"])):
                    selected = item
                    break
        if selected is None:
            return self._emergency_portable_git_artifact()

        filename = str(selected["name"])
        match = _GIT_PORTABLE_RE.fullmatch(filename)
        assert match is not None
        version = match.group("version")
        official_url = selected.get("browser_download_url")
        if not isinstance(official_url, str):
            return self._emergency_portable_git_artifact()
        digest_value = selected.get("digest")
        digest = ""
        if isinstance(digest_value, str) and digest_value.lower().startswith("sha256:"):
            digest = digest_value.split(":", 1)[1].lower()
        if not _SHA256_RE.fullmatch(digest):
            try:
                digest = self._git_checksum_from_companion(assets, filename)
            except (
                OSError,
                urllib.error.URLError,
                RuntimeDownloadError,
                RuntimeUnavailableError,
            ):
                digest = ""
        if not _SHA256_RE.fullmatch(digest):
            emergency = self._emergency_portable_git_artifact()
            if emergency.version != version:
                return emergency
            digest = emergency.sha256

        return self._portable_git_artifact(
            tag=tag,
            version=version,
            filename=filename,
            digest=digest,
            official_url=official_url,
        )

    @staticmethod
    def _portable_git_urls(
        tag: str, filename: str, official_url: str
    ) -> tuple[str, ...]:
        quoted_tag = urllib.parse.quote(tag, safe=".-_")
        quoted_name = urllib.parse.quote(filename, safe=".-_")
        return (
            official_url,
            f"https://mirrors.huaweicloud.com/git-for-windows/{quoted_tag}/{quoted_name}",
            "https://registry.npmmirror.com/-/binary/"
            f"git-for-windows/{quoted_tag}/{quoted_name}",
        )

    def _portable_git_artifact(
        self,
        *,
        tag: str,
        version: str,
        filename: str,
        digest: str,
        official_url: str,
    ) -> DownloadArtifact:
        urls = self._portable_git_urls(tag, filename, official_url)
        for url in urls:
            _validate_https_url(url, GIT_TRUSTED_HOSTS)
        return DownloadArtifact(
            version=version,
            filename=filename,
            urls=urls,
            sha256=digest.lower(),
            trusted_hosts=GIT_TRUSTED_HOSTS,
            kind="self-extracting-7z",
        )

    def _emergency_portable_git_artifact(self) -> DownloadArtifact:
        tag = GIT_EMERGENCY_RELEASE["tag"]
        version = GIT_EMERGENCY_RELEASE["version"]
        filename = GIT_EMERGENCY_RELEASE["filename"]
        digest = GIT_EMERGENCY_RELEASE["sha256"]
        official_url = (
            "https://github.com/git-for-windows/git/releases/download/"
            f"{urllib.parse.quote(tag, safe='.-_')}/"
            f"{urllib.parse.quote(filename, safe='.-_')}"
        )
        if not _GIT_PORTABLE_RE.fullmatch(filename) or not _SHA256_RE.fullmatch(digest):
            raise RuntimeSecurityError("内置 PortableGit 应急清单无效")
        return self._portable_git_artifact(
            tag=tag,
            version=version,
            filename=filename,
            digest=digest,
            official_url=official_url,
        )

    def _git_checksum_from_companion(
        self, assets: Sequence[Any], filename: str
    ) -> str:
        expected_names = {
            f"{filename}.sha256".lower(),
            "sha256sums.txt",
            "sha256sum.txt",
        }
        for item in assets:
            self._check_cancelled()
            if not isinstance(item, Mapping):
                continue
            name = item.get("name")
            url = item.get("browser_download_url")
            if (
                isinstance(name, str)
                and name.lower() in expected_names
                and isinstance(url, str)
            ):
                raw = self._request_bytes(
                    url,
                    trusted_hosts=GIT_TRUSTED_HOSTS,
                    max_bytes=512 * 1024,
                    timeout=self.metadata_timeout,
                )
                try:
                    return self._checksum_for(raw, filename)
                except RuntimeSecurityError:
                    continue
        return ""

    @staticmethod
    def _checksum_for(data: bytes, filename: str) -> str:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise RuntimeSecurityError("校验文件编码无效") from exc
        for line in text.splitlines():
            parts = line.strip().split(maxsplit=1)
            if len(parts) != 2 or not _SHA256_RE.fullmatch(parts[0]):
                continue
            listed = parts[1].lstrip("*").strip()
            if listed == filename:
                return parts[0].lower()
        raise RuntimeSecurityError(f"校验文件中找不到 {filename}")

    def _request_bytes(
        self,
        url: str,
        *,
        trusted_hosts: frozenset[str],
        max_bytes: int,
        timeout: float,
        headers: Mapping[str, str] | None = None,
    ) -> bytes:
        self._check_cancelled()
        deadline = self._monotonic() + max(0.01, float(timeout))
        response = self._open_url(url, trusted_hosts, timeout, headers)
        with contextlib.closing(response):
            self._check_cancelled()
            self._validate_response(response, trusted_hosts, max_bytes)
            chunks: list[bytes] = []
            size = 0
            while True:
                self._check_cancelled()
                if self._monotonic() > deadline:
                    raise RuntimeDownloadError("元数据请求超过允许时间")
                chunk = _read_response_chunk(
                    response,
                    min(64 * 1024, max_bytes + 1 - size),
                )
                self._check_cancelled()
                if self._monotonic() > deadline:
                    raise RuntimeDownloadError("元数据请求超过允许时间")
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
                if size > max_bytes:
                    raise RuntimeDownloadError("下载内容超过允许大小")
            self._check_cancelled()
            return b"".join(chunks)

    def _download_artifact(
        self,
        artifact: DownloadArtifact,
        target: Path,
        status_cb: Callable[[str], None] | None = None,
    ) -> None:
        failures: list[str] = []
        for index, url in enumerate(artifact.urls):
            self._check_cancelled()
            try:
                self._download_file(
                    url,
                    target,
                    trusted_hosts=artifact.trusted_hosts,
                    expected_sha256=artifact.sha256,
                    max_bytes=300 * 1024 * 1024,
                    timeout=self.download_timeout,
                )
                return
            except RuntimeCancelledError:
                with contextlib.suppress(FileNotFoundError):
                    target.unlink()
                raise
            except (OSError, urllib.error.URLError, RuntimeErrorBase) as exc:
                failures.append(f"{urllib.parse.urlsplit(url).hostname}: {exc}")
                if isinstance(exc, _SlowDownloadError) and index + 1 < len(
                    artifact.urls
                ):
                    self._emit(
                        status_cb or self._status_callback,
                        "当前下载源过慢，正在切换到下一个源…",
                    )
                with contextlib.suppress(FileNotFoundError):
                    target.unlink()
        raise RuntimeDownloadError("所有下载源均失败：" + "；".join(failures))

    def _download_file(
        self,
        url: str,
        target: Path,
        *,
        trusted_hosts: frozenset[str],
        expected_sha256: str,
        max_bytes: int,
        timeout: float,
    ) -> None:
        self._check_cancelled()
        started = self._monotonic()
        response = self._open_url(url, trusted_hosts, timeout, None)
        temporary = target.with_suffix(target.suffix + ".part")
        digest = hashlib.sha256()
        size = 0
        try:
            with contextlib.closing(response):
                self._check_cancelled()
                expected_size = self._validate_response(
                    response, trusted_hosts, max_bytes
                )
                hard_limit = (
                    self.download_known_timeout
                    if expected_size is not None
                    else self.download_unknown_timeout
                )
                samples: deque[tuple[float, int]] = deque([(started, 0)])
                last_eta_check = started
                slow_windows = 0
                with temporary.open("wb") as stream:
                    while True:
                        self._check_cancelled()
                        chunk = _read_response_chunk(response, 1024 * 1024)
                        self._check_cancelled()
                        now = self._monotonic()
                        if size == 0 and now - started > timeout:
                            raise _SlowDownloadError(
                                "连接或首字节等待超过允许时间"
                            )
                        if now - started > hard_limit:
                            raise _SlowDownloadError(
                                f"当前下载源超过 {hard_limit:g} 秒时限"
                            )
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > max_bytes:
                            raise RuntimeDownloadError("运行时安装包超过允许大小")
                        if expected_size is not None and size > expected_size:
                            raise RuntimeDownloadError(
                                "运行时安装包超过服务器声明的大小"
                            )
                        digest.update(chunk)
                        stream.write(chunk)
                        samples.append((now, size))

                        cutoff = now - self.download_window
                        while len(samples) > 1 and samples[1][0] <= cutoff:
                            samples.popleft()
                        if (
                            expected_size is not None
                            and size < expected_size
                            and now - last_eta_check >= self.download_window
                        ):
                            sample_time, sample_size = samples[0]
                            sample_span = now - sample_time
                            speed = (
                                (size - sample_size) / sample_span
                                if sample_span > 0
                                else 0.0
                            )
                            eta = (
                                (expected_size - size) / speed
                                if speed > 0
                                else float("inf")
                            )
                            slow_windows = (
                                slow_windows + 1
                                if eta > self.download_eta_limit
                                else 0
                            )
                            last_eta_check = now
                            if slow_windows >= 2:
                                raise _SlowDownloadError(
                                    "按当前速度预计剩余下载时间超过 "
                                    f"{self.download_eta_limit:g} 秒"
                                )
            self._check_cancelled()
            if expected_size is not None and size != expected_size:
                raise RuntimeDownloadError("运行时安装包下载不完整")
            if digest.hexdigest().lower() != expected_sha256.lower():
                raise RuntimeSecurityError("运行时安装包 SHA-256 校验失败")
            self._check_cancelled()
            temporary.replace(target)
        finally:
            with contextlib.suppress(FileNotFoundError):
                temporary.unlink()

    def _open_url(
        self,
        url: str,
        trusted_hosts: frozenset[str],
        timeout: float,
        headers: Mapping[str, str] | None,
    ) -> Any:
        _validate_https_url(url, trusted_hosts)
        request_headers = {
            "User-Agent": "PiWebLauncher/2.1",
            "Accept-Encoding": "identity",
        }
        if headers:
            request_headers.update(headers)
        request = urllib.request.Request(url, headers=request_headers)
        try:
            if self._urlopen is not None:
                response = self._urlopen(request, timeout=timeout)
            else:
                opener = urllib.request.build_opener(_TrustedRedirectHandler(trusted_hosts))
                response = opener.open(request, timeout=timeout)
        except HTTPException as exc:
            raise RuntimeDownloadError(f"下载请求失败：{exc}") from exc
        final_url = response.geturl() if hasattr(response, "geturl") else url
        _validate_https_url(final_url, trusted_hosts)
        return response

    @staticmethod
    def _validate_response(
        response: Any, trusted_hosts: frozenset[str], max_bytes: int
    ) -> int | None:
        final_url = response.geturl() if hasattr(response, "geturl") else None
        if final_url:
            _validate_https_url(final_url, trusted_hosts)
        status = getattr(response, "status", 200)
        if status is not None and not 200 <= int(status) < 300:
            raise RuntimeDownloadError(f"下载服务器返回 HTTP {status}")
        headers = getattr(response, "headers", {})
        length = headers.get("Content-Length") if hasattr(headers, "get") else None
        if length:
            try:
                parsed_length = int(length)
                if parsed_length < 0:
                    raise ValueError
                if parsed_length > max_bytes:
                    raise RuntimeDownloadError("下载内容超过允许大小")
            except ValueError as exc:
                raise RuntimeDownloadError("服务器返回了无效 Content-Length") from exc
            return parsed_length
        return None

    @staticmethod
    def _safe_extract_zip(
        archive: Path, destination: Path, cancel_event: Any | None = None
    ) -> None:
        _raise_if_cancelled(cancel_event)
        destination.mkdir(parents=True, exist_ok=True)
        total_size = 0
        try:
            bundle = zipfile.ZipFile(archive)
        except zipfile.BadZipFile as exc:
            raise RuntimeSecurityError("Node.js 安装包不是有效 ZIP") from exc
        with bundle:
            entries = bundle.infolist()
            if len(entries) > 20_000:
                raise RuntimeSecurityError("Node.js ZIP 文件数量异常")
            for info in entries:
                _raise_if_cancelled(cancel_event)
                name = info.filename.replace("\\", "/")
                pure = PurePosixPath(name)
                mode = (info.external_attr >> 16) & 0xFFFF
                if (
                    not name
                    or "\x00" in name
                    or pure.is_absolute()
                    or not pure.parts
                    or any(part in ("", ".", "..") for part in pure.parts)
                    or (pure.parts and ":" in pure.parts[0])
                    or stat.S_ISLNK(mode)
                ):
                    raise RuntimeSecurityError(f"ZIP 包含不安全路径：{info.filename}")
                total_size += info.file_size
                if total_size > 800 * 1024 * 1024:
                    raise RuntimeSecurityError("Node.js ZIP 解压体积异常")
                target = destination.joinpath(*pure.parts)
                if not _is_relative_to(target, destination):
                    raise RuntimeSecurityError(f"ZIP 路径越界：{info.filename}")
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(info, "r") as source, target.open("wb") as output:
                    while True:
                        _raise_if_cancelled(cancel_event)
                        chunk = source.read(1024 * 1024)
                        _raise_if_cancelled(cancel_event)
                        if not chunk:
                            break
                        output.write(chunk)

    @staticmethod
    def _deploy_directory(
        source: Path, target: Path, cancel_event: Any | None = None
    ) -> None:
        _raise_if_cancelled(cancel_event)
        if not source.is_dir():
            raise RuntimeUnavailableError(f"待部署目录不存在：{source}")
        target.parent.mkdir(parents=True, exist_ok=True)
        backup = target.with_name(f".{target.name}.backup-{uuid.uuid4().hex}")
        had_old = target.exists()
        try:
            _raise_if_cancelled(cancel_event)
            if had_old:
                target.replace(backup)
            _raise_if_cancelled(cancel_event)
            source.replace(target)
        except BaseException:
            if had_old and backup.exists() and not target.exists():
                backup.replace(target)
            raise
        else:
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)

    def _verify_signature(self, path: Path, label: str) -> None:
        self._check_cancelled()
        verifier = self._signature_verifier
        if verifier is not None:
            try:
                valid = bool(verifier(path))
            except RuntimeCancelledError:
                raise
            except Exception as exc:
                raise RuntimeSecurityError(
                    f"{label} 数字签名验证失败：{exc}"
                ) from exc
            self._check_cancelled()
            if not valid:
                raise RuntimeSecurityError(
                    f"{label} 没有有效的 Authenticode 签名"
                )
            return
        if not self.require_signatures:
            return
        try:
            valid = bool(_win_verify_trust(path))
        except Exception as exc:
            raise RuntimeSecurityError(f"{label} 数字签名验证失败：{exc}") from exc
        if not valid:
            raise RuntimeSecurityError(f"{label} 没有有效的 Authenticode 签名")
        self._check_cancelled()
        details = self._authenticode_details(path)
        self._check_cancelled()
        if details.get("Status") != "Valid":
            raise RuntimeSecurityError(f"{label} Authenticode 状态不是 Valid")
        subject = str(details.get("Subject") or "")
        common_name = self._subject_common_name(subject)
        expected = EXPECTED_SIGNER_COMMON_NAMES.get(label)
        if expected is not None and common_name not in expected:
            raise RuntimeSecurityError(
                f"{label} 签名发布者发生变化：{common_name or '未知'}；"
                "请先更新启动器"
            )

    def _authenticode_details(self, path: Path) -> dict[str, str]:
        system_root = self.environ.get("SystemRoot", r"C:\Windows")
        powershell = (
            Path(system_root)
            / "System32"
            / "WindowsPowerShell"
            / "v1.0"
            / "powershell.exe"
        )
        escaped = str(path).replace("'", "''")
        script = (
            "$OutputEncoding=[Console]::OutputEncoding="
            "[Text.UTF8Encoding]::new($false);"
            f"$s=Get-AuthenticodeSignature -LiteralPath '{escaped}';"
            "[PSCustomObject]@{Status=[string]$s.Status;"
            "Subject=[string]$s.SignerCertificate.Subject;"
            "Thumbprint=[string]$s.SignerCertificate.Thumbprint}"
            "|ConvertTo-Json -Compress"
        )
        encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        result = self._run_process(
            [
                str(powershell),
                "-NoProfile",
                "-NonInteractive",
                "-EncodedCommand",
                encoded,
            ],
            timeout=20,
        )
        if result.returncode != 0:
            raise RuntimeSecurityError(
                f"PowerShell 签名检查失败（{result.returncode}）"
            )
        try:
            value = json.loads((result.stdout or "").lstrip("\ufeff").strip())
        except (json.JSONDecodeError, TypeError) as exc:
            raise RuntimeSecurityError("PowerShell 返回了无效签名信息") from exc
        if not isinstance(value, Mapping):
            raise RuntimeSecurityError("PowerShell 返回了无效签名信息")
        return {
            "Status": str(value.get("Status") or ""),
            "Subject": str(value.get("Subject") or ""),
            "Thumbprint": str(value.get("Thumbprint") or ""),
        }

    @staticmethod
    def _subject_common_name(subject: str) -> str:
        match = re.search(r"(?:^|,\s*)CN=([^,]+)", subject)
        return match.group(1).strip() if match else ""

    def _normalise_path_entry(self, entry: str) -> str:
        value = entry.strip().strip('"')
        env_upper = {key.upper(): val for key, val in self.environ.items()}
        value = _ENV_VAR_RE.sub(
            lambda match: env_upper.get(match.group(1).upper(), match.group(0)), value
        )
        value = ntpath.normpath(value)
        return ntpath.normcase(value).rstrip("\\/")

    @staticmethod
    def _read_hkcu_path() -> str:
        if os.name != "nt":
            return ""
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                value, _ = winreg.QueryValueEx(key, "Path")
                return str(value)
        except FileNotFoundError:
            return ""

    @staticmethod
    def _write_hkcu_path(value: str) -> None:
        if os.name != "nt":
            return
        import winreg

        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            "Environment",
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            winreg.SetValueEx(key, "Path", 0, winreg.REG_EXPAND_SZ, value)

    @staticmethod
    def _broadcast_environment_change() -> None:
        if os.name != "nt":
            return
        result = ctypes.c_size_t()
        ctypes.windll.user32.SendMessageTimeoutW(
            0xFFFF,  # HWND_BROADCAST
            0x001A,  # WM_SETTINGCHANGE
            0,
            "Environment",
            0x0002,  # SMTO_ABORTIFHUNG
            5000,
            ctypes.byref(result),
        )

    def _cache_mapping(self) -> MutableMapping[str, Any]:
        if isinstance(self.state, Mapping):
            runtime = self.state.get("runtime")
        else:
            runtime = getattr(self.state, "runtime", None)
        if not isinstance(runtime, MutableMapping):
            runtime = {}
            if isinstance(self.state, MutableMapping):
                self.state["runtime"] = runtime
            else:
                setattr(self.state, "runtime", runtime)
        return runtime

    def _cache_get(self, key: str) -> Any:
        if isinstance(self.state, Mapping):
            runtime = self.state.get("runtime")
        else:
            runtime = getattr(self.state, "runtime", None)
        if isinstance(runtime, Mapping) and key in runtime:
            return runtime[key]
        if isinstance(self.state, Mapping):
            return self.state.get(key)
        return getattr(self.state, key, None)

    def _cached_path(self, key: str) -> Path | None:
        value = self._cache_get(key)
        if not isinstance(value, str) or not value:
            return None
        path = Path(value)
        return path.resolve(strict=False) if path.is_file() else None

    @staticmethod
    def _node_toolchain_fingerprint(*paths: Path | None) -> str | None:
        """Detect changed runtime files before trusting a cached version.

        This is cache invalidation, not a substitute for signature checks.
        """
        records: list[tuple[str, int, int, int]] = []
        try:
            for path in paths:
                if path is None:
                    return None
                resolved = path.resolve(strict=True)
                metadata = resolved.stat()
                records.append((
                    str(resolved), metadata.st_size,
                    metadata.st_mtime_ns, metadata.st_ctime_ns,
                ))
        except OSError:
            return None
        return json.dumps(records, separators=(",", ":"))

    def _remember_node(self, info: RuntimeInfo) -> None:
        self._check_cancelled()
        runtime = self._cache_mapping()
        runtime.update(
            {
                "node_exe": str(info.node_exe) if info.node_exe else None,
                "npm_cmd": str(info.npm_cmd) if info.npm_cmd else None,
                "npx_cmd": str(info.npx_cmd) if info.npx_cmd else None,
                "npm_prefix": str(info.npm_prefix or self.npm_global_prefix),
                "node_version": info.node_version,
                "node_fingerprint": self._node_toolchain_fingerprint(
                    info.node_exe, info.npm_cmd, info.npx_cmd,
                ),
            }
        )
        self._save_state()

    def _remember_git(self, info: RuntimeInfo) -> None:
        self._check_cancelled()
        runtime = self._cache_mapping()
        runtime.update(
            {
                "git_exe": str(info.git_exe) if info.git_exe else None,
                "bash_exe": str(info.bash_exe) if info.bash_exe else None,
                "git_version": info.git_version,
            }
        )
        self._save_state()

    def _save_state(self) -> None:
        self._check_cancelled()
        if self._state_saver is not None:
            self._state_saver(self.state)

    @staticmethod
    def _emit(callback: Callable[[str], None] | None, message: str) -> None:
        if callback is not None:
            callback(message)


__all__ = [
    "DownloadArtifact",
    "GIT_RELEASE_API",
    "MIN_NODE_VERSION",
    "NODE_INDEX_URL",
    "RuntimeCancelledError",
    "RuntimeDownloadError",
    "RuntimeErrorBase",
    "RuntimeManager",
    "RuntimeSecurityError",
    "RuntimeUnavailableError",
]
