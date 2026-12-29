"""Fast npm package inspection, registry checks, and exact-version updates."""

from __future__ import annotations

import json
import os
import queue
import re
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing, suppress
from http.client import HTTPException
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from .models import (
    DEFAULT_PACKAGE_SPECS,
    InstallResult,
    PackageSpec,
    PackageState,
    RegistryCacheEntry,
    RegistryResult,
    UpdateAction,
    UpdateDecision,
)
from .semver import SemVer, compare


REGISTRY_BASE_URL = "https://registry.npmjs.org"
REGISTRY_MIRROR_BASE_URL = "https://registry.npmmirror.com"
REGISTRY_BASE_URLS = (REGISTRY_BASE_URL, REGISTRY_MIRROR_BASE_URL)
INSTALL_REGISTRY_URLS = REGISTRY_BASE_URLS
TRUSTED_REGISTRY_HOSTS = frozenset(
    {"registry.npmjs.org", "registry.npmmirror.com"}
)
REGISTRY_TIMEOUT_SECONDS = 3.0
MAX_REGISTRY_BYTES = 256 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_INSTALL_OUTPUT = 64 * 1024
INSTALL_TIMEOUT_SECONDS = 15 * 60

_PACKAGE_NAME_RE = re.compile(
    r"^(?:@[a-z0-9][a-z0-9._~-]*/)?[a-z0-9][a-z0-9._~-]*$",
    re.ASCII,
)


class TrustedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject HTTPS downgrades and redirects outside explicitly trusted hosts."""

    def __init__(self, trusted_hosts: Iterable[str]) -> None:
        super().__init__()
        self.trusted_hosts = frozenset(
            host.lower().rstrip(".") for host in trusted_hosts
        )

    def redirect_request(
        self,
        request: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        _validate_https_url(newurl, self.trusted_hosts)
        return super().redirect_request(request, fp, code, msg, headers, newurl)


def global_modules_dir(prefix: Path | str) -> Path:
    """Return npm's global module directory for a Windows-style prefix."""

    root = Path(prefix)
    direct = root / "node_modules"
    unix_style = root / "lib" / "node_modules"
    if direct.exists() or os.name == "nt" or not unix_style.exists():
        return direct
    return unix_style


def package_directory(prefix: Path | str, package_name: str) -> Path:
    _validate_package_name(package_name)
    parts = package_name.split("/")
    return global_modules_dir(prefix).joinpath(*parts)


def inspect_global_package(
    prefix: Path | str,
    spec: PackageSpec,
    *,
    max_manifest_bytes: int = MAX_MANIFEST_BYTES,
) -> PackageState:
    """Inspect a global package using only bounded local file reads."""

    try:
        package_dir = package_directory(prefix, spec.name)
    except ValueError as exc:
        return PackageState(spec.name, False, reason=str(exc))
    manifest_path = package_dir / "package.json"
    base = {
        "name": spec.name,
        "package_dir": package_dir,
        "manifest_path": manifest_path,
    }
    try:
        with manifest_path.open("rb") as stream:
            raw = stream.read(max_manifest_bytes + 1)
    except FileNotFoundError:
        return PackageState(**base, complete=False, reason="package.json missing")
    except OSError as exc:
        return PackageState(
            **base,
            complete=False,
            reason=f"cannot read package.json: {exc}",
        )
    if len(raw) > max_manifest_bytes:
        return PackageState(
            **base,
            complete=False,
            reason="package.json exceeds size limit",
        )
    try:
        manifest = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return PackageState(
            **base,
            complete=False,
            reason=f"invalid package.json: {exc}",
        )
    if not isinstance(manifest, dict):
        return PackageState(
            **base,
            complete=False,
            reason="package.json must contain an object",
        )
    if manifest.get("name") != spec.name:
        return PackageState(
            **base,
            complete=False,
            reason="package name does not match",
        )
    version = manifest.get("version")
    if not isinstance(version, str):
        return PackageState(
            **base,
            complete=False,
            reason="package version is missing",
        )
    try:
        SemVer.parse(version)
    except (TypeError, ValueError) as exc:
        return PackageState(
            **base,
            complete=False,
            reason=f"invalid package version: {exc}",
        )

    entry_value = _select_bin_entry(manifest.get("bin"), spec)
    if entry_value is None:
        return PackageState(
            **base,
            complete=False,
            version=version,
            reason="required executable entry is missing",
        )
    entry_path = _safe_child(package_dir, entry_value)
    if entry_path is None:
        return PackageState(
            **base,
            complete=False,
            version=version,
            reason="executable entry escapes package directory",
        )
    if not entry_path.is_file():
        return PackageState(
            **base,
            complete=False,
            version=version,
            entry_path=entry_path,
            reason="executable entry file is missing",
        )

    for relative_path in spec.required_paths:
        required_path = _safe_child(package_dir, relative_path)
        if required_path is None:
            return PackageState(
                **base,
                complete=False,
                version=version,
                entry_path=entry_path,
                reason=f"required path is unsafe: {relative_path}",
            )
        if not required_path.exists():
            return PackageState(
                **base,
                complete=False,
                version=version,
                entry_path=entry_path,
                reason=f"required path is missing: {relative_path}",
            )
    return PackageState(
        **base,
        complete=True,
        version=version,
        entry_path=entry_path,
    )


def resolve_npm_prefix(
    *,
    runtime_prefix: Path | str | None = None,
    state_prefix: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
    specs: Sequence[PackageSpec] = DEFAULT_PACKAGE_SPECS,
) -> Path:
    """Resolve a user-global prefix without overlooking an existing install.

    Explicit runtime/state values win when they contain a validated target
    package. Otherwise an existing ``%APPDATA%\\npm`` install is preferred.
    """

    env = os.environ if environ is None else environ
    appdata = env.get("APPDATA")
    appdata_prefix = Path(appdata) / "npm" if appdata else None
    candidates = _unique_paths((runtime_prefix, state_prefix, appdata_prefix))

    for candidate in candidates:
        if any(inspect_global_package(candidate, spec).complete for spec in specs):
            return candidate
    if appdata_prefix is not None and appdata_prefix.exists():
        return appdata_prefix
    for candidate in candidates:
        if candidate.exists():
            return candidate
    if appdata_prefix is not None:
        return appdata_prefix
    if runtime_prefix is not None:
        return Path(runtime_prefix)
    if state_prefix is not None:
        return Path(state_prefix)
    raise RuntimeError("cannot determine npm prefix because APPDATA is unavailable")


class RegistryClient:
    """Bounded npm registry client with conditional requests."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        base_urls: Iterable[str] | None = None,
        trusted_hosts: Iterable[str] = TRUSTED_REGISTRY_HOSTS,
        opener: Any | None = None,
        timeout: float = REGISTRY_TIMEOUT_SECONDS,
        max_bytes: int = MAX_REGISTRY_BYTES,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.trusted_hosts = frozenset(
            host.lower().rstrip(".") for host in trusted_hosts
        )
        if base_url is not None and base_urls is not None:
            raise ValueError("base_url and base_urls are mutually exclusive")
        configured_urls: Iterable[str]
        if base_urls is not None:
            configured_urls = base_urls
        elif base_url is not None:
            configured_urls = (base_url,)
        else:
            configured_urls = REGISTRY_BASE_URLS
        self.base_urls = _normalize_registry_urls(
            configured_urls,
            self.trusted_hosts,
        )
        # Compatibility for callers that inspect the former single-source field.
        self.base_url = self.base_urls[0]
        self.opener = opener or urllib.request.build_opener(
            TrustedRedirectHandler(self.trusted_hosts)
        )
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.monotonic = monotonic

    def fetch_latest(
        self,
        package_name: str,
        cache: RegistryCacheEntry | None = None,
        *,
        timeout: float | None = None,
    ) -> RegistryResult:
        try:
            _validate_package_name(package_name)
        except ValueError as exc:
            return RegistryResult(package_name, error=str(exc))
        request_timeout = self.timeout if timeout is None else timeout
        if request_timeout <= 0:
            return RegistryResult(package_name, error="registry check timed out")
        deadline = self.monotonic() + request_timeout
        errors: list[str] = []
        for index, base_url in enumerate(self.base_urls):
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                errors.append("registry check timed out")
                break
            # Reserve part of the shared budget for every remaining source. This
            # prevents an unresponsive official endpoint from consuming the
            # entire fetch_many budget before the mirror can be attempted.
            source_timeout = remaining / (len(self.base_urls) - index)
            result = self._fetch_latest_from(
                base_url,
                package_name,
                cache,
                timeout=source_timeout,
            )
            if result.available:
                return result
            hostname = urllib.parse.urlsplit(base_url).hostname or base_url
            errors.append(f"{hostname}: {result.error or 'version unavailable'}")
        return RegistryResult(package_name, error="; ".join(errors))

    def _fetch_latest_from(
        self,
        base_url: str,
        package_name: str,
        cache: RegistryCacheEntry | None,
        *,
        timeout: float,
    ) -> RegistryResult:
        deadline = self.monotonic() + timeout
        encoded_name = urllib.parse.quote(package_name, safe="")
        url = f"{base_url}/{encoded_name}/latest"
        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "User-Agent": "PiWebLauncher/2.1",
        }
        if cache is not None and _valid_etag(cache.etag):
            headers["If-None-Match"] = cache.etag  # type: ignore[assignment]
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                raise TimeoutError("registry request timed out")
            response = self._open(request, remaining)
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                return _not_modified_result(package_name, cache, exc.headers)
            return RegistryResult(
                package_name,
                error=f"registry returned HTTP {exc.code}",
            )
        except (OSError, HTTPException, ValueError) as exc:
            return RegistryResult(
                package_name,
                error=f"registry request failed: {exc}",
            )

        try:
            with closing(response):
                final_url = (
                    response.geturl()
                    if callable(getattr(response, "geturl", None))
                    else url
                )
                _validate_https_url(final_url, self.trusted_hosts)
                status = getattr(response, "status", None)
                if status is None and callable(getattr(response, "getcode", None)):
                    status = response.getcode()
                if status == 304:
                    return _not_modified_result(
                        package_name,
                        cache,
                        getattr(response, "headers", {}),
                    )
                if status not in (None, 200):
                    return RegistryResult(
                        package_name,
                        error=f"registry returned HTTP {status}",
                    )
                response_headers = getattr(response, "headers", {})
                content_length = _header(response_headers, "Content-Length")
                if content_length is not None:
                    try:
                        if int(content_length) > self.max_bytes:
                            raise ValueError("registry response exceeds size limit")
                    except ValueError as exc:
                        if "exceeds" in str(exc):
                            raise
                        raise ValueError(
                            "registry returned an invalid Content-Length"
                        ) from exc
                raw = self._read_response_body(response, deadline)
                payload = json.loads(raw.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("registry response must be an object")
                response_name = payload.get("name")
                if response_name is not None and response_name != package_name:
                    raise ValueError("registry package name does not match")
                version = payload.get("version")
                if not isinstance(version, str):
                    raise ValueError("registry version is missing")
                SemVer.parse(version)
                return RegistryResult(
                    package_name=package_name,
                    version=version,
                    etag=_clean_etag(_header(response_headers, "ETag")),
                )
        except (
            OSError,
            HTTPException,
            UnicodeDecodeError,
            json.JSONDecodeError,
            TypeError,
            ValueError,
        ) as exc:
            return RegistryResult(
                package_name,
                error=f"invalid registry response: {exc}",
            )

    def _read_response_body(self, response: Any, deadline: float) -> bytes:
        """Read a bounded response body while enforcing the source deadline."""

        chunks: list[bytes] = []
        size = 0
        read_chunk = getattr(response, "read1", None)
        if not callable(read_chunk):
            read_chunk = response.read
        while True:
            if self.monotonic() >= deadline:
                raise TimeoutError("registry response body timed out")
            amount = min(64 * 1024, self.max_bytes + 1 - size)
            if amount <= 0:
                raise ValueError("registry response exceeds size limit")
            chunk = read_chunk(amount)
            if self.monotonic() > deadline:
                raise TimeoutError("registry response body timed out")
            if not chunk:
                break
            if not isinstance(chunk, bytes):
                raise TypeError("registry response body must be bytes")
            chunks.append(chunk)
            size += len(chunk)
            if size > self.max_bytes:
                raise ValueError("registry response exceeds size limit")
        return b"".join(chunks)

    def fetch_many(
        self,
        package_names: Iterable[str],
        cache: Mapping[str, RegistryCacheEntry] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, RegistryResult]:
        """Fetch all package versions concurrently under one time budget."""

        names = tuple(dict.fromkeys(package_names))
        if not names:
            return {}
        cache_entries = cache or {}
        budget = max(0.0, self.timeout if timeout is None else timeout)
        if budget <= 0:
            return {
                name: RegistryResult(name, error="registry check timed out")
                for name in names
            }

        deadline = self.monotonic() + budget
        completed: queue.Queue[tuple[str, RegistryResult]] = queue.Queue()

        def fetch(name: str) -> None:
            try:
                result = self.fetch_latest(
                    name,
                    cache_entries.get(name),
                    timeout=budget,
                )
            except Exception as exc:  # defensive boundary around injected clients
                result = RegistryResult(
                    name,
                    error=f"registry worker failed: {exc}",
                )
            # This queue is private to the call. A result arriving after the
            # deadline cannot mutate the already-returned result mapping.
            completed.put((name, result))

        pending = set(names)
        for index, name in enumerate(names):
            if self.monotonic() >= deadline:
                break
            threading.Thread(
                target=fetch,
                args=(name,),
                name=f"piweb-registry-worker-{index}",
                daemon=True,
            ).start()

        results: dict[str, RegistryResult] = {}
        while pending:
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                break
            try:
                name, result = completed.get(timeout=remaining)
            except queue.Empty:
                break
            if name not in pending:
                continue
            results[name] = result
            pending.remove(name)

        for name in pending:
            results[name] = RegistryResult(
                name,
                error="registry check timed out",
            )
        return {name: results[name] for name in names}

    def _open(self, request: urllib.request.Request, timeout: float) -> Any:
        if callable(getattr(self.opener, "open", None)):
            return self.opener.open(request, timeout=timeout)
        if callable(self.opener):
            return self.opener(request, timeout=timeout)
        raise TypeError("registry opener must be callable or expose open()")


def decide_update(
    local: PackageState,
    latest: RegistryResult | str | None,
) -> UpdateDecision:
    """Select an update action without using npm as an existence probe."""

    if isinstance(latest, str):
        latest_result = RegistryResult(local.name, version=latest)
    elif latest is None:
        latest_result = RegistryResult(local.name, error="version unavailable")
    else:
        latest_result = latest
    latest_version = latest_result.version

    if latest_result.error is not None or latest_version is None:
        if local.complete:
            return UpdateDecision(
                package_name=local.name,
                action=UpdateAction.OFFLINE,
                local=local,
                latest_version=None,
                message="无法检查更新，继续使用已安装版本",
                can_launch=True,
            )
        return UpdateDecision(
            package_name=local.name,
            action=UpdateAction.BLOCKED,
            local=local,
            latest_version=None,
            message="本地包不可用，且无法取得最新版本",
            can_launch=False,
        )

    try:
        SemVer.parse(latest_version)
    except (TypeError, ValueError):
        return decide_update(
            local,
            RegistryResult(local.name, error="invalid latest version"),
        )
    if not local.complete or local.version is None:
        return UpdateDecision(
            package_name=local.name,
            action=UpdateAction.INSTALL,
            local=local,
            latest_version=latest_version,
            message=f"正在安装 {local.name} {latest_version}",
            can_launch=False,
        )

    precedence = compare(local.version, latest_version)
    if precedence == 0:
        return UpdateDecision(
            package_name=local.name,
            action=UpdateAction.KEEP,
            local=local,
            latest_version=latest_version,
            message=f"{local.name} 已是最新版",
            can_launch=True,
        )
    if precedence < 0:
        return UpdateDecision(
            package_name=local.name,
            action=UpdateAction.UPDATE,
            local=local,
            latest_version=latest_version,
            message=f"正在更新 {local.name}: {local.version} → {latest_version}",
            can_launch=True,
        )
    return UpdateDecision(
        package_name=local.name,
        action=UpdateAction.AHEAD,
        local=local,
        latest_version=latest_version,
        message=f"{local.name} 本地版本高于 registry，跳过降级",
        can_launch=True,
    )


def decide_updates(
    local_states: Mapping[str, PackageState],
    latest_results: Mapping[str, RegistryResult],
) -> dict[str, UpdateDecision]:
    return {
        name: decide_update(state, latest_results.get(name))
        for name, state in local_states.items()
    }


class PackageManager:
    """Coordinates local inspection, registry queries, and npm updates."""

    def __init__(
        self,
        npm_cmd: Path | str,
        *,
        node_exe: Path | str | None = None,
        npm_prefix: Path | str | None = None,
        state_prefix: Path | str | None = None,
        specs: Sequence[PackageSpec] = DEFAULT_PACKAGE_SPECS,
        registry: RegistryClient | None = None,
        install_registry_urls: Iterable[str] = INSTALL_REGISTRY_URLS,
        install_trusted_hosts: Iterable[str] = TRUSTED_REGISTRY_HOSTS,
        runner: Callable[..., Any] | None = None,
        environ: Mapping[str, str] | None = None,
        install_timeout: float = INSTALL_TIMEOUT_SECONDS,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self.npm_cmd = Path(npm_cmd)
        self.node_exe = Path(node_exe) if node_exe is not None else None
        self.specs = tuple(specs)
        self.environ = dict(os.environ if environ is None else environ)
        self.npm_prefix = resolve_npm_prefix(
            runtime_prefix=npm_prefix,
            state_prefix=state_prefix,
            environ=self.environ,
            specs=self.specs,
        )
        self.registry = registry or RegistryClient()
        self.install_trusted_hosts = frozenset(
            host.lower().rstrip(".") for host in install_trusted_hosts
        )
        self.install_registry_urls = _normalize_registry_urls(
            install_registry_urls,
            self.install_trusted_hosts,
        )
        self.runner = subprocess.run if runner is None else runner
        self._uses_default_runner = runner is None
        self.install_timeout = install_timeout
        self.cancel_event = cancel_event
        self._specs_by_name = {spec.name: spec for spec in self.specs}

    def inspect(self, package_name: str) -> PackageState:
        spec = self._specs_by_name.get(package_name)
        if spec is None:
            raise KeyError(f"package is not managed: {package_name}")
        return inspect_global_package(self.npm_prefix, spec)

    def inspect_all(self) -> dict[str, PackageState]:
        return {spec.name: inspect_global_package(self.npm_prefix, spec) for spec in self.specs}

    def check_latest(
        self,
        cache: Mapping[str, RegistryCacheEntry] | None = None,
        *,
        timeout: float = REGISTRY_TIMEOUT_SECONDS,
    ) -> dict[str, RegistryResult]:
        return self.registry.fetch_many(
            (spec.name for spec in self.specs),
            cache,
            timeout=timeout,
        )

    def plan(
        self,
        local_states: Mapping[str, PackageState],
        latest_results: Mapping[str, RegistryResult],
    ) -> dict[str, UpdateDecision]:
        return {
            spec.name: decide_update(
                local_states[spec.name],
                latest_results.get(spec.name),
            )
            for spec in self.specs
        }

    def install_exact(self, decision: UpdateDecision) -> InstallResult:
        """Run one exact npm install and verify the package from disk again."""

        if decision.package_name not in self._specs_by_name:
            raise KeyError(f"package is not managed: {decision.package_name}")
        if not decision.needs_install:
            return InstallResult(
                decision=decision,
                state=decision.local,
                success=decision.can_launch,
                fallback_available=decision.local.complete,
            )
        version = decision.latest_version
        if version is None:
            raise ValueError("an install decision requires latest_version")
        SemVer.parse(version)
        if self._cancel_requested():
            return InstallResult(
                decision=decision,
                state=decision.local,
                success=False,
                error="npm install cancelled",
                fallback_available=decision.local.complete,
            )
        package_argument = f"{decision.package_name}@{version}"
        returncode: int | None = None
        state = decision.local
        attempt_outputs: list[str] = []
        attempt_errors: list[str] = []
        for registry_url in self.install_registry_urls:
            if self._cancel_requested():
                attempt_errors.append("npm install cancelled")
                break
            npm_arguments = [
                "install",
                "--global",
                "--prefix",
                str(self.npm_prefix),
                "--no-audit",
                "--no-fund",
                "--no-update-notifier",
                "--registry",
                registry_url,
                package_argument,
            ]
            command = self._npm_command(npm_arguments)
            output = ""
            command_error: str | None = None
            cancelled = False
            if self._uses_default_runner:
                (
                    returncode,
                    stdout,
                    stderr,
                    command_error,
                    cancelled,
                ) = self._run_cancellable_process(command)
                output = _join_output(
                    stdout,
                    stderr,
                )
            else:
                try:
                    completed = self.runner(
                        command,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=self.install_timeout,
                        env=self.environ,
                        shell=False,
                        check=False,
                    )
                    returncode = int(completed.returncode)
                    output = _join_output(
                        getattr(completed, "stdout", ""),
                        getattr(completed, "stderr", ""),
                    )
                    if returncode != 0:
                        command_error = f"npm exited with code {returncode}"
                except subprocess.TimeoutExpired as exc:
                    returncode = None
                    output = _join_output(exc.stdout, exc.stderr)
                    command_error = "npm install timed out"
                except OSError as exc:
                    returncode = None
                    command_error = f"cannot start npm: {exc}"

            hostname = urllib.parse.urlsplit(registry_url).hostname or registry_url
            if output:
                attempt_outputs.append(f"[{hostname}]\n{output}")
            state = self.inspect(decision.package_name)
            if cancelled:
                attempt_errors.append(f"{hostname}: {command_error}")
                break
            exact_version = (
                state.complete
                and state.version is not None
                and str(SemVer.parse(state.version)) == str(SemVer.parse(version))
            )
            if command_error is None and exact_version:
                return InstallResult(
                    decision=decision,
                    state=state,
                    success=True,
                    returncode=returncode,
                    output=_limit_output("\n".join(attempt_outputs)),
                    fallback_available=False,
                )
            if command_error is None:
                command_error = (
                    "npm completed but installed package failed "
                    "version/integrity check"
                )
            attempt_errors.append(f"{hostname}: {command_error}")

        return InstallResult(
            decision=decision,
            state=state,
            success=False,
            returncode=returncode,
            output=_limit_output("\n".join(attempt_outputs)),
            error="; ".join(attempt_errors),
            fallback_available=(
                decision.local.complete
                and state.complete
                and decision.local.version is not None
                and state.version == decision.local.version
            ),
        )

    def _cancel_requested(self) -> bool:
        return self.cancel_event is not None and self.cancel_event.is_set()

    def _run_cancellable_process(
        self,
        command: Sequence[str],
    ) -> tuple[int | None, str, str, str | None, bool]:
        """Run npm while polling for launcher cancellation and timeout."""

        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "env": self.environ,
            "shell": False,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
        else:
            popen_kwargs["start_new_session"] = True

        try:
            process = subprocess.Popen(list(command), **popen_kwargs)
        except OSError as exc:
            return None, "", "", f"cannot start npm: {exc}", False

        deadline = time.monotonic() + self.install_timeout
        while True:
            if self._cancel_requested() and process.poll() is None:
                self._terminate_process_tree(process)
                stdout, stderr = self._collect_stopped_process(process)
                return (
                    process.returncode,
                    stdout,
                    stderr,
                    "npm install cancelled",
                    True,
                )

            remaining = deadline - time.monotonic()
            if remaining <= 0 and process.poll() is None:
                self._terminate_process_tree(process)
                stdout, stderr = self._collect_stopped_process(process)
                return (
                    process.returncode,
                    stdout,
                    stderr,
                    "npm install timed out",
                    False,
                )
            try:
                stdout, stderr = process.communicate(
                    timeout=max(0.001, min(0.1, remaining))
                )
            except subprocess.TimeoutExpired:
                continue
            returncode = int(process.returncode)
            error = (
                None if returncode == 0 else f"npm exited with code {returncode}"
            )
            return returncode, stdout or "", stderr or "", error, False

    @staticmethod
    def _terminate_process_tree(process: subprocess.Popen[str]) -> None:
        """Best-effort termination of npm and all descendants it created."""

        if process.poll() is not None:
            return
        if os.name == "nt":
            try:
                subprocess.run(
                    [
                        "taskkill.exe",
                        "/PID",
                        str(process.pid),
                        "/T",
                        "/F",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                    shell=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.SubprocessError):
                pass
        else:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except (OSError, ProcessLookupError):
                pass

        try:
            process.wait(timeout=1)
            return
        except subprocess.TimeoutExpired:
            pass

        if os.name != "nt":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (OSError, ProcessLookupError):
                pass
        if process.poll() is None:
            with suppress(OSError):
                process.kill()

    @staticmethod
    def _collect_stopped_process(
        process: subprocess.Popen[str],
    ) -> tuple[str, str]:
        try:
            stdout, stderr = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            with suppress(OSError):
                process.kill()
            stdout, stderr = process.communicate()
        return stdout or "", stderr or ""

    def _npm_command(self, arguments: Sequence[str]) -> list[str]:
        """Prefer npm's JavaScript entry point and avoid a shell on Windows."""

        npm_cli = self.npm_cmd.parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
        if (
            self.node_exe is not None
            and self.node_exe.is_file()
            and npm_cli.is_file()
        ):
            return [str(self.node_exe), str(npm_cli), *arguments]

        if os.name == "nt" and self.npm_cmd.suffix.lower() in {".cmd", ".bat"}:
            system_root = self.environ.get("SystemRoot", r"C:\Windows")
            command_processor = self.environ.get(
                "COMSPEC", str(Path(system_root) / "System32" / "cmd.exe")
            )
            command_line = subprocess.list2cmdline(
                ["call", str(self.npm_cmd), *arguments]
            )
            return [command_processor, "/d", "/s", "/c", command_line]

        return [str(self.npm_cmd), *arguments]

    def apply(
        self,
        decisions: Mapping[str, UpdateDecision],
    ) -> dict[str, InstallResult]:
        return {
            name: self.install_exact(decision)
            for name, decision in decisions.items()
            if decision.needs_install
        }


def _validate_package_name(package_name: str) -> None:
    if not isinstance(package_name, str) or not _PACKAGE_NAME_RE.fullmatch(
        package_name
    ):
        raise ValueError(f"unsafe npm package name: {package_name!r}")
    if ".." in package_name.split("/"):
        raise ValueError(f"unsafe npm package name: {package_name!r}")


def _select_bin_entry(raw_bin: Any, spec: PackageSpec) -> str | None:
    if isinstance(raw_bin, str) and raw_bin:
        return raw_bin
    if not isinstance(raw_bin, dict):
        return None
    for bin_name in spec.bin_names:
        candidate = raw_bin.get(bin_name)
        if isinstance(candidate, str) and candidate:
            return candidate
    return None


def _safe_child(parent: Path, relative: str) -> Path | None:
    if not isinstance(relative, str) or not relative:
        return None
    candidate_path = Path(relative.replace("/", os.sep))
    if candidate_path.is_absolute():
        return None
    try:
        parent_resolved = parent.resolve(strict=False)
        child_resolved = (parent / candidate_path).resolve(strict=False)
        child_resolved.relative_to(parent_resolved)
    except (OSError, ValueError):
        return None
    return child_resolved


def _unique_paths(values: Iterable[Path | str | None]) -> tuple[Path, ...]:
    result: list[Path] = []
    seen: set[str] = set()
    for value in values:
        if value is None:
            continue
        path = Path(value).expanduser()
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            continue
        seen.add(key)
        result.append(path)
    return tuple(result)


def _normalize_registry_urls(
    values: Iterable[str],
    trusted_hosts: Iterable[str],
) -> tuple[str, ...]:
    """Validate, normalize and de-duplicate configured registry endpoints."""

    if isinstance(values, str):
        values = (values,)
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise ValueError("registry URL must be a string")
        normalized = value.rstrip("/")
        _validate_https_url(normalized, trusted_hosts)
        key = normalized.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(normalized)
    if not result:
        raise ValueError("at least one registry URL is required")
    return tuple(result)


def _validate_https_url(url: str, trusted_hosts: Iterable[str]) -> None:
    parsed = urllib.parse.urlsplit(url)
    hosts = frozenset(host.lower().rstrip(".") for host in trusted_hosts)
    hostname = (parsed.hostname or "").lower().rstrip(".")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("registry URL has an invalid port") from exc
    if (
        parsed.scheme.lower() != "https"
        or hostname not in hosts
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
    ):
        raise ValueError("registry URL is not a trusted HTTPS endpoint")


def _valid_etag(value: str | None) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 512
        and "\r" not in value
        and "\n" not in value
    )


def _clean_etag(value: str | None) -> str | None:
    return value if _valid_etag(value) else None


def _header(headers: Any, name: str) -> str | None:
    if callable(getattr(headers, "get", None)):
        value = headers.get(name)
        return value if isinstance(value, str) else None
    return None


def _not_modified_result(
    package_name: str,
    cache: RegistryCacheEntry | None,
    headers: Any,
) -> RegistryResult:
    if cache is None:
        return RegistryResult(
            package_name,
            error="registry returned 304 without a cached version",
        )
    try:
        SemVer.parse(cache.version)
    except (TypeError, ValueError):
        return RegistryResult(
            package_name,
            error="cached registry version is invalid",
        )
    return RegistryResult(
        package_name=package_name,
        version=cache.version,
        etag=_clean_etag(_header(headers, "ETag")) or cache.etag,
        not_modified=True,
    )


def _join_output(stdout: Any, stderr: Any) -> str:
    def normalize(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
        return str(value)

    combined = "\n".join(
        item for item in (normalize(stdout).strip(), normalize(stderr).strip()) if item
    )
    return _limit_output(combined)


def _limit_output(value: str) -> str:
    if len(value) <= MAX_INSTALL_OUTPUT:
        return value
    return value[-MAX_INSTALL_OUTPUT:]
