"""Top-level orchestration for the PiWeb Windows launcher."""

from __future__ import annotations

import ipaddress
import os
import socket
import sys
import threading
import time
import traceback
import webbrowser
from collections.abc import Iterator
from concurrent.futures.thread import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping

from . import backend as backend_api
from .backend import BackendEvent, BackendManager, build_url
from .diagnostics import display_text
from .models import (
    PIWEB_PACKAGE,
    PI_AGENT_PACKAGE,
    LauncherState,
    PackageState,
    RegistryCacheEntry,
    RegistryResult,
    RuntimeInfo,
    UpdateAction,
    UpdateDecision,
)
from .mutex import NamedMutex
from .packages import PackageManager
from .runtime import RuntimeManager
from .settings import SettingsStore, valid_host, valid_port
from .state import StateStore, valid_registry_cache_entry
from .ui import ModernPiWebWindow, WindowHandlers


MUTEX_NAME = r"Local\PiWebLauncher.Update.v2"
REGISTRY_TIMEOUT_SECONDS = 3.0
REGISTRY_FAST_WAIT_SECONDS = 0.8
REGISTRY_CACHE_TTL = timedelta(hours=6)
SHUTDOWN_JOIN_SECONDS = 12.0
PACKAGE_LABELS = {PI_AGENT_PACKAGE.name: "Pi", PIWEB_PACKAGE.name: "Pi Web"}


def _port_problem(host: str, port: int) -> str:
    """An unanswered HTTP request is not evidence that npm can replace files.

    Test local bindability without listening or sending requests. Do not hold
    a socket across npm or startup. A remote or unresolved target cannot be
    proven idle this way and must fail closed.
    """
    if host.lower() == "localhost":
        addresses = [(socket.AF_INET, ("127.0.0.1", port))]
        if socket.has_ipv6:
            addresses.append((socket.AF_INET6, ("::1", port)))
    else:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            # A slow DNS resolver must not keep an update or shutdown waiting.
            addresses = []
            resolved = threading.Event()

            def resolve() -> None:
                try:
                    entries = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
                    addresses.extend((family, addr) for family, _, _, _, addr in entries)
                except (OSError, UnicodeError):
                    pass
                finally:
                    resolved.set()

            threading.Thread(target=resolve, name="piweb-resolve", daemon=True).start()
            if not resolved.wait(0.5) or not addresses:
                return "无法解析主机名，请核对地址和网络后重试"
        else:
            family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
            addresses = [(family, (host, port))]
    try:
        for family, endpoint in addresses:
            with socket.socket(family, socket.SOCK_STREAM) as probe:
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                probe.bind(endpoint)
    except OSError:
        return "无法确认端口空闲，请停止占用该端口的服务或核对本机地址后重试"
    return ""


def _default_data_root(environ: Mapping[str, str]) -> Path:
    local_app_data = environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "PiWebLauncher"
    return Path.home() / "AppData" / "Local" / "PiWebLauncher"


class PiWebApplication:
    """Coordinate UI, runtime discovery, package updates and the backend."""

    def __init__(
        self,
        *,
        environ: Mapping[str, str] | None = None,
        data_root: Path | str | None = None,
        state_store: StateStore | None = None,
        settings_store: SettingsStore | None = None,
        runtime_factory: Callable[..., RuntimeManager] = RuntimeManager,
        package_factory: Callable[..., PackageManager] = PackageManager,
        backend_factory: Callable[..., BackendManager] = BackendManager,
        window_factory: Callable[..., ModernPiWebWindow] = ModernPiWebWindow,
        mutex: NamedMutex | None = None,
        registry_fast_wait: float = REGISTRY_FAST_WAIT_SECONDS,
        registry_timeout: float = REGISTRY_TIMEOUT_SECONDS,
        now: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        shutdown_join: float = SHUTDOWN_JOIN_SECONDS,
    ) -> None:
        self.environ = dict(os.environ if environ is None else environ)
        self.data_root = (
            Path(data_root)
            if data_root is not None
            else _default_data_root(self.environ)
        )
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.state_store = state_store or StateStore(self.data_root / "state.json")
        self.settings_store = settings_store or SettingsStore(
            self.data_root / "settings.json"
        )
        self.state: LauncherState = self.state_store.load()
        self.settings = self.settings_store.load()
        self._settings_error = getattr(self.settings_store, "last_error", None)
        self._error_title = ""
        self._runtime_factory = runtime_factory
        self._package_factory = package_factory
        self._mutex = mutex or NamedMutex(MUTEX_NAME)
        self._mutex_owned = False
        self._cancel = threading.Event()
        self._operation_lock = threading.RLock()
        self._operation_thread: threading.Thread | None = None
        self._service_id = 0
        self._active_url = ""
        self._shared = False
        self._uncertain = False
        self._attempted_url = ""
        self._attempted_target: tuple[str, int] | None = None
        self._shared_targets: dict[tuple[str, int], None] = {}
        self._idle_targets: set[tuple[str, int]] = set()
        self._owned_process = None
        self._registry_generation = 0
        self._registry_note = ""
        self._install_note = ""
        self._runtime_cache_warning = ""
        self._settings_lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._log_lock = threading.Lock()
        self._shutdown_lock = threading.RLock()
        self._backend_closed = False
        self._shutdown_waited = False
        self._shutdown_error = ""
        self._bootstrap_thread: threading.Thread | None = None
        self._mutex_release_waiter: threading.Thread | None = None
        self._registry_fast_wait = max(0.0, float(registry_fast_wait))
        self._registry_timeout = max(
            self._registry_fast_wait,
            float(registry_timeout),
        )
        self._now = now or (lambda: datetime.now(UTC))
        self._monotonic = monotonic
        self._shutdown_join = max(0.0, float(shutdown_join))
        self.runtime_info: RuntimeInfo | None = None
        self.runtime_manager: RuntimeManager | None = None
        self.package_manager: PackageManager | None = None
        self.package_states: dict[str, PackageState] = {}
        self.piweb_entry: Path | None = None

        self.backend = backend_factory(
            self.data_root / "backend.log",
            on_output=self._on_backend_output,
            on_event=self._on_backend_event,
        )
        # The UI cancels before flushing settings. Backend cleanup happens
        # later, so an in-flight health check needs the earlier signal too.
        if hasattr(self.backend, "browser_cancel_event"):
            self.backend.browser_cancel_event = self._cancel
        handlers = WindowHandlers(
            on_toggle_service=self._on_toggle_service,
            on_auto_update_changed=self._on_auto_update_changed,
            on_target_changed=self._on_target_changed,
            on_open_web=self._on_open_web,
            on_open_log=self._on_open_log,
            on_exit=self._request_shutdown,
        )
        if hasattr(handlers, "on_theme_changed"):
            handlers.on_theme_changed = self._on_theme_changed
        if hasattr(handlers, "on_check_updates"):
            handlers.on_check_updates = self._on_check_updates
        if hasattr(handlers, "on_recheck"):
            handlers.on_recheck = self._on_recheck
        self.window = window_factory(
            handlers=handlers,
            host=self.settings.host,
            port=self.settings.port,
            use_custom_target=self.settings.use_custom_target,
            auto_update=self.settings.auto_update,
        )
        self._workbench(
            theme=self.settings.theme, active_url="", pending_url="",
            shared=False, uncertain=False, can_stop_owned=False,
            busy=False, operation="", error="", update_summary="",
            node_version="", git_version="", pi_version="", web_version="",
        )
        if self._settings_error:
            self._status("无法读取设置", self._settings_error, "error")

    def _workbench(self, **changes: Any) -> None:
        update = getattr(self.window, "set_workbench", None)
        if update is not None:
            update(**changes)

    def _log(self, message: str) -> None:
        append = getattr(self.window, "append_launcher_output", None)
        if append is not None:
            append(f"[{self._now().astimezone():%H:%M:%S}] {display_text(message)}")

    def _status(self, title: str, detail: str = "", level: str = "info") -> None:
        title, detail = display_text(title), display_text(detail)
        with self._operation_lock:
            self.window.set_status(title, detail, level)
            message = f"{title} · {detail}" if detail else title
            self._log(message)
            if level == "error":
                self._error_title = title
                self._workbench(error=message)

    def _busy(self, operation: str, detail: str = "") -> None:
        self.window.set_busy(bool(operation), detail or operation or None)
        self._workbench(busy=bool(operation), operation=operation)

    def _owns_current_process(self) -> bool:
        process = self._owned_process
        try:
            return (
                process is not None
                and getattr(self.backend, "process", None) is process
                and not getattr(self.backend, "existing_service", False)
                and process.poll() is None
            )
        except OSError:
            return False

    def _service(self, url: str = "", *, shared: bool = False, uncertain: bool = False) -> None:
        if shared and self._attempted_target:
            self._shared_targets[self._attempted_target] = None
            self._idle_targets.discard(self._attempted_target)
        if not uncertain:
            self._owned_process = getattr(self.backend, "process", None) if url and not shared else None
        self._active_url, self._shared, self._uncertain = url, shared, uncertain
        self.window.set_service_state(bool(url))
        self._workbench(
            active_url=url, shared=shared, uncertain=uncertain,
            pending_url=self._attempted_url if uncertain else "",
            can_stop_owned=uncertain and self._owns_current_process(),
        )

    @contextmanager
    def _operation(
        self, name: str, *, propagate: bool = False, generation: int | None = None,
    ) -> Iterator[bool]:
        # Claim before publishing progress. A second action must never queue
        # behind a slow start/update (including between run() and bootstrap).
        current = threading.current_thread()
        with self._operation_lock:
            bootstrap = self._bootstrap_thread
            accepted = not (
                self._cancel.is_set()
                or self._operation_thread is not None
                or (generation is not None and generation != self._service_id)
                or (bootstrap and bootstrap is not current and bootstrap.is_alive())
            )
            if accepted and self._settings_error:
                # Invalid settings disable service actions. Keep the repair
                # instructions instead of clearing them for a busy/stopped hint.
                self._status("无法读取设置", self._settings_error, "error")
                accepted = False
            if accepted:
                self._operation_thread = current
        if not accepted:
            yield False
            return
        try:
            with self._operation_lock:
                if not self._cancel.is_set() and (generation is None or generation == self._service_id):
                    self._busy(name)
                    self._error_title = ""
                    self._workbench(error="")
                else:
                    accepted = False
            yield accepted
        except Exception as exc:
            if not self._cancel.is_set():
                self._record_exception(name, exc)
                detail = display_text(exc, 360)
                if name == "检查更新":
                    self._update_result(f"更新失败 · {detail}。请检查网络和 npm 权限后重试")
                elif name == "准备环境":
                    # A failed preflight never submitted a start. Leave the
                    # initial unknown state so the workbench can offer Retry.
                    if not self._active_url and not self._uncertain:
                        self._service()
                    if not self._install_note:
                        self._update_result(f"检查中断 · {detail}")
                self._status(f"{name}失败", f"{detail}。请查看 launcher.log 后重试", "error")
            if propagate:
                raise
        finally:
            with self._operation_lock:
                # Only retire idle addresses after the last installation
                # guard. A former service can return during a registry query.
                for endpoint in self._idle_targets:
                    self._shared_targets.pop(endpoint, None)
                self._idle_targets.clear()
                self._operation_thread = None
                if not self._cancel.is_set():
                    self._busy("")

    def run(self) -> int:
        """Acquire the update lock, bootstrap in the background and run the UI."""

        try:
            if not self._mutex.acquire():
                target_url = build_url(
                    self.settings.active_host,
                    self.settings.active_port,
                )
                if not self._settings_error and backend_api.is_piweb_ready(
                    self.settings.active_host,
                    self.settings.active_port,
                ):
                    if not self._cancel.is_set() and not webbrowser.open(target_url, new=2):
                        self._status("打开网页失败", f"请手动访问 {target_url}", "warning")
                else:
                    self._status("启动器已运行", "尚未确认服务就绪，请在原窗口查看状态", "warning")
                self.window.close()
                return 0
            self._mutex_owned = True
            if not self._settings_error:
                self._bootstrap_thread = threading.Thread(
                    target=self._bootstrap_guarded,
                    name="piweb-bootstrap",
                    daemon=True,
                )
                self._bootstrap_thread.start()
            result = self.window.run()
        finally:
            self.shutdown()
        if self._shutdown_error:
            raise RuntimeError(self._shutdown_error)
        return result

    def _request_shutdown(self) -> None:
        # Do not wait for Node or the log viewer inside the native close
        # callback. run() always performs the full cleanup after the UI loop.
        if not self._cancel.is_set():
            self._cancel.set()
            self._busy("正在退出")

    def shutdown(self) -> None:
        self._request_shutdown()
        with self._shutdown_lock:
            with self._operation_lock:
                bootstrap = self._operation_thread or self._bootstrap_thread
            if not self._backend_closed:
                self._backend_closed = True
                try:
                    self.backend.close()
                except Exception as exc:
                    self._record_exception("退出", exc)
                    self._shutdown_error = f"退出时未能确认服务已停止，请检查 launcher.log。{display_text(exc)}"
                    self._status("关闭失败", self._shutdown_error, "error")
                else:
                    self._log("已断开，外部服务未停止" if self._shared else "启动器已关闭")
                    self._service()
            if (
                not self._shutdown_waited
                and bootstrap is not None
                and bootstrap is not threading.current_thread()
                and bootstrap.is_alive()
            ):
                bootstrap.join(self._shutdown_join)
                self._shutdown_waited = True
            bootstrap_alive = bool(bootstrap is not None and bootstrap.is_alive())
            # Never release the update mutex while a worker can still mutate a
            # runtime or npm prefix. If the bounded join expires, one daemon
            # waiter releases it as soon as the bootstrap thread truly exits.
            if self._mutex_owned:
                if bootstrap_alive and bootstrap is not None:
                    self._start_mutex_release_waiter_locked(bootstrap)
                else:
                    self._release_mutex_once_locked()

    def _start_mutex_release_waiter_locked(
        self, bootstrap: threading.Thread
    ) -> None:
        if self._mutex_release_waiter is not None:
            return

        def wait_and_release() -> None:
            bootstrap.join()
            with self._shutdown_lock:
                self._release_mutex_once_locked()

        waiter = threading.Thread(
            target=wait_and_release,
            name="piweb-mutex-release",
            daemon=True,
        )
        self._mutex_release_waiter = waiter
        waiter.start()

    def _release_mutex_once_locked(self) -> None:
        if not self._mutex_owned:
            return
        # Serialize release with a late registry-cache writer. Since shutdown
        # set cancellation before reaching here, no new writer can enter later.
        with self._state_lock:
            if not self._mutex_owned:
                return
            self._mutex.release()
            self._mutex_owned = False

    def _bootstrap_guarded(self) -> None:
        self._bootstrap(propagate=False)

    def _save_runtime_state(self, state: LauncherState) -> None:
        # Runtime hints are advisory. A read-only cache should not invalidate
        # already verified Node.js/Git binaries.
        with self._state_lock:
            if self._cancel.is_set():
                return
            try:
                self.state_store.save(state)
            except (OSError, ValueError) as exc:
                self._runtime_cache_warning = "环境缓存保存失败，请检查目录权限"
                self._record_exception("保存环境缓存", exc)

    def _bootstrap(
        self, *, propagate: bool = True, manual_target: tuple[str, int] | None = None,
    ) -> None:
        with self._operation("准备环境", propagate=propagate) as accepted:
            if not accepted or self._active_url or self._uncertain:
                return
            with self._settings_lock:
                auto_update = bool(self.settings.auto_update)
            self.runtime_info = None
            self.package_manager = None
            self.package_states = {}
            self._workbench(node_version="", git_version="", pi_version="", web_version="")
            self._new_check("自动检查已开启" if auto_update else "自动更新已关闭")
            busy_detail = (
                "正在并行检查运行环境和软件更新"
                if auto_update
                else "自动更新已关闭，正在使用本地快速路径"
            )
            self._status(
                "正在检查 PiWeb 环境",
                busy_detail,
                "info",
            )
            self._runtime_cache_warning = ""
            self.runtime_manager = self._runtime_factory(
                launcher_dir=Path(sys.executable).parent,
                state=self.state,
                state_saver=self._save_runtime_state,
                environ=self.environ,
                status_callback=self._runtime_status,
                cancel_event=self._cancel,
            )

            preflight_manager = self._preflight_manager()
            package_names = tuple(
                spec.name for spec in getattr(
                    preflight_manager,
                    "specs",
                    (PIWEB_PACKAGE, PI_AGENT_PACKAGE),
                )
            )
            cache_fresh = auto_update and self._registry_cache_is_fresh(
                package_names
            )
            registry_probe: tuple[
                threading.Event,
                dict[str, Any],
                float,
            ] | None = None
            if auto_update and not cache_fresh:
                registry_probe = self._start_registry_probe(preflight_manager)

            with ThreadPoolExecutor(
                max_workers=2,
                thread_name_prefix="piweb-bootstrap",
            ) as executor:
                runtime_future = executor.submit(
                    self.runtime_manager.ensure_runtime,
                    self._runtime_status,
                )
                package_future = executor.submit(preflight_manager.inspect_all)
                runtime = runtime_future.result()
                local_states = package_future.result()
                prefix = preflight_manager.npm_prefix

            if self._cancel.is_set():
                return
            self._workbench(
                node_version=runtime.node_version or "",
                git_version=runtime.git_version or "",
            )
            if runtime.node_exe is None or runtime.npm_cmd is None:
                raise RuntimeError("Node.js 或 npm 准备失败")
            if runtime.git_exe is None or runtime.bash_exe is None:
                raise RuntimeError("Git 或 Git Bash 准备失败")

            self.runtime_info = runtime
            process_environment = self.runtime_manager.environment_for(runtime)
            self.package_manager = self._package_factory(
                runtime.npm_cmd,
                node_exe=runtime.node_exe,
                npm_prefix=runtime.npm_prefix or prefix,
                state_prefix=self.state.npm_prefix,
                environ=process_environment,
                cancel_event=self._cancel,
            )
            if self.package_manager.npm_prefix != prefix:
                local_states = self.package_manager.inspect_all()

            self._package_versions(local_states)
            if cache_fresh:
                self._registry_note = self._cache_note(package_names) + " · 6 小时缓存"
            elif not auto_update and any(not item.complete for item in local_states.values()):
                self._registry_note = "自动更新已关闭，仅修复缺失组件"
            elif not auto_update:
                previous = self._cache_note(package_names)
                if previous:
                    self._registry_note += f" · {previous}"
            latest_results = self._select_registry_results(
                manager=self.package_manager,
                local_states=local_states,
                auto_update=auto_update,
                cache_fresh=cache_fresh,
                registry_probe=registry_probe,
            )
            warnings = self._apply_packages(local_states, latest_results, target=manual_target)
            if self._cancel.is_set():
                return

            runtime_warnings = list(runtime.warnings)
            if self._runtime_cache_warning:
                runtime_warnings.append(self._runtime_cache_warning)
            if runtime.path_changed:
                runtime_warnings.append(
                    "Node.js 已加入用户 PATH；已打开的终端需重新打开"
                )
            warnings.extend(runtime_warnings)
            with self._settings_lock:
                start_host = self.settings.active_host
                start_port = self.settings.active_port
            if manual_target is not None:
                start_host, start_port = manual_target
            self._start_backend(
                start_host,
                start_port,
                open_browser=manual_target is None,
                warnings=warnings,
            )

    def _package_versions(self, local_states: Mapping[str, PackageState]) -> None:
        def version(name: str) -> str:
            state = local_states.get(name)
            return state.version if state and state.complete and state.version else ""

        self._workbench(
            pi_version=version(PI_AGENT_PACKAGE.name),
            web_version=version(PIWEB_PACKAGE.name),
        )

    def _apply_packages(
        self, local_states: dict[str, PackageState], latest: Mapping[str, RegistryResult],
        *, target: tuple[str, int] | None = None, manual: bool = False,
    ) -> list[str]:
        """Share the two-package install and verification path with manual checks."""
        manager = self.package_manager
        if manager is None:
            raise RuntimeError("请先完成运行环境检查")
        self.piweb_entry = None
        try:
            decisions = manager.plan(local_states, latest)
            changed, warnings = self._apply_decisions(local_states, decisions, target=target)
            if self._cancel.is_set():
                return []
            web = local_states.get(PIWEB_PACKAGE.name)
            if web is None or not web.complete or web.entry_path is None:
                reason = web.reason if web is not None else "未找到"
                raise RuntimeError(f"PiWeb 安装不可用：{reason}")
        except Exception as exc:
            self._update_result(f"组件处理失败 · {display_text(exc, 180)}")
            raise
        finally:
            self.package_states = local_states
            self._package_versions(local_states)
        self.piweb_entry = web.entry_path
        summary = []
        if changed:
            summary.append("已安装 " + "、".join(changed))
        summary.extend(warnings)
        with self._state_lock:
            self.state.npm_prefix = str(manager.npm_prefix)
            self.state.packages = {
                name: state.version
                for name, state in local_states.items()
                if state.complete and state.version is not None
            }
            self.state.verified_at = self._now().isoformat()
            try:
                self.state_store.save(self.state)
            except (OSError, ValueError) as exc:
                warnings.append("版本缓存保存失败，请检查目录权限")
                summary.append(warnings[-1])
                self._record_exception("保存组件缓存", exc)
        # Automatic plans may use the local versions while the registry is
        # still pending. Only a completed manual query can claim no change.
        if not summary:
            checked = manual and all(
                name in latest and latest[name].available for name in PACKAGE_LABELS
            )
            summary.append("本地组件可用，无需更改" if checked else "本次使用本地版本")
        self._update_result("；".join(summary))
        return warnings

    def _new_check(self, note: str) -> None:
        with self._state_lock:
            self._registry_generation += 1
            self._registry_note = note
            self._install_note = ""
            self._workbench(update_summary=note)

    def _cache_note(self, names: tuple[str, ...]) -> str:
        checks = []
        for name in names:
            entry = self.state.registry.get(name)
            if not entry or not entry.checked_at or not valid_registry_cache_entry(entry):
                return ""
            try:
                checked = datetime.fromisoformat(entry.checked_at)
                if checked.tzinfo is None:
                    checked = checked.replace(tzinfo=UTC)
                checks.append(checked.astimezone())
            except (OSError, OverflowError, ValueError):
                return ""
        return f"上次检查 {min(checks):%m-%d %H:%M}" if checks else ""

    def _update_result(self, message: str) -> str:
        with self._state_lock:
            self._install_note = message
            summary = display_text(" · ".join(filter(None, (self._registry_note, message))))
            self._workbench(update_summary=summary)
            self._log(summary)
            return summary

    def _preflight_manager(self) -> PackageManager:
        app_data = self.environ.get("APPDATA")
        fallback_prefix = (
            Path(self.state.npm_prefix)
            if self.state.npm_prefix
            else Path(app_data) / "npm"
            if app_data
            else self.data_root / "npm"
        )
        manager = self._package_factory(
            fallback_prefix / "npm.cmd",
            npm_prefix=fallback_prefix,
            state_prefix=self.state.npm_prefix,
            environ=self.environ,
            cancel_event=self._cancel,
        )
        return manager

    def _start_registry_probe(
        self,
        manager: PackageManager,
    ) -> tuple[threading.Event, dict[str, Any], float]:
        """Start a bounded daemon registry check without delaying shutdown."""

        completed = threading.Event()
        holder: dict[str, Any] = {}
        started = self._monotonic()

        def check() -> None:
            try:
                with self._state_lock:
                    registry_cache = {
                        name: entry
                        for name, entry in self.state.registry.items()
                        if valid_registry_cache_entry(entry)
                    }
                holder["results"] = manager.check_latest(
                    registry_cache,
                    timeout=self._registry_timeout,
                )
            except Exception as exc:  # defensive boundary around injected clients
                holder["error"] = exc
            finally:
                completed.set()

        threading.Thread(
            target=check,
            name="piweb-registry-probe",
            daemon=True,
        ).start()
        return completed, holder, started

    def _select_registry_results(
        self,
        *,
        manager: PackageManager,
        local_states: Mapping[str, PackageState],
        auto_update: bool,
        cache_fresh: bool,
        registry_probe: tuple[threading.Event, dict[str, Any], float] | None,
    ) -> dict[str, RegistryResult]:
        cached = self._cached_registry_results(local_states)
        local_complete = all(state.complete for state in local_states.values())

        if not auto_update and local_complete:
            self._status(
                "正在使用本地版本",
                "自动更新已关闭，已跳过联网版本检查",
                "info",
            )
            return self._local_version_results(local_states)

        if auto_update and cache_fresh:
            return cached

        if registry_probe is None:
            registry_probe = self._start_registry_probe(manager)

        # An expired version can still repair a missing copy offline, but
        # must not trigger an update of a working installation.
        fallback = {
            name: result
            for name, result in cached.items()
            if not local_states[name].complete
            or self._registry_cache_is_fresh((name,))
        }
        completed, holder, started = registry_probe
        wait_budget = (
            self._registry_fast_wait if local_complete else self._registry_timeout
        )
        wait_seconds = max(0.0, started + wait_budget - self._monotonic())
        if local_complete and any(
            decision.needs_install
            for decision in manager.plan(local_states, cached).values()
        ):
            # Keep the previous no-wait path, preferring a completed probe.
            wait_seconds = 0.0
        if completed.wait(wait_seconds):
            results = self._probe_results(holder, local_states)
            self._store_registry_results(results)
        elif local_complete:
            self._schedule_late_registry_result(
                manager,
                local_states,
                registry_probe,
            )
            return self._merge_registry_results(
                fallback, self._local_version_results(local_states)
            )
        else:
            results = self._registry_error_results(
                local_states, "registry check timed out"
            )

        merged = self._merge_registry_results(results, fallback)
        if not auto_update:
            # A repair query returns versions for both packages. Pin every
            # complete package to its inspected version for this launch.
            merged = self._merge_registry_results(
                self._local_version_results(local_states), merged
            )
        return merged

    def _schedule_late_registry_result(
        self,
        manager: PackageManager,
        local_states: Mapping[str, PackageState],
        probe: tuple[threading.Event, dict[str, Any], float],
    ) -> threading.Thread:
        completed, holder, _started = probe
        snapshot = dict(local_states)
        with self._state_lock:
            generation = self._registry_generation
            self._registry_note = "后台检查中"

        def finish() -> None:
            completed.wait()
            if self._cancel.is_set():
                return
            results = self._probe_results(holder, snapshot)
            decisions = manager.plan(snapshot, results)
            update_names = [
                PACKAGE_LABELS[decision.package_name]
                for decision in decisions.values()
                if decision.action is UpdateAction.UPDATE
            ]
            # A later explicit check owns both the summary and the cache.
            # Never replace service status or prompt a network readiness test.
            with self._state_lock:
                if generation != self._registry_generation or self._cancel.is_set():
                    return
                self._store_registry_results(results)
                if update_names:
                    self._registry_note += f" · {'、'.join(update_names)} 有新版本，尚未应用"
                self._update_result(self._install_note)

        worker = threading.Thread(
            target=finish,
            name="piweb-registry-cache",
            daemon=True,
        )
        worker.start()
        return worker

    def _probe_results(
        self,
        holder: Mapping[str, Any],
        local_states: Mapping[str, PackageState],
    ) -> dict[str, RegistryResult]:
        raw = holder.get("results")
        if isinstance(raw, Mapping):
            return {
                name: result
                for name, result in raw.items()
                if isinstance(name, str) and isinstance(result, RegistryResult)
            }
        error = holder.get("error")
        return self._registry_error_results(
            local_states,
            f"registry worker failed: {error}" if error else "registry unavailable",
        )

    @staticmethod
    def _registry_error_results(
        local_states: Mapping[str, PackageState],
        error: str,
    ) -> dict[str, RegistryResult]:
        return {
            name: RegistryResult(name, error=error)
            for name in local_states
        }

    def _cached_registry_results(
        self,
        local_states: Mapping[str, PackageState],
    ) -> dict[str, RegistryResult]:
        results: dict[str, RegistryResult] = {}
        for name in local_states:
            entry = self.state.registry.get(name)
            if not valid_registry_cache_entry(entry):
                results[name] = RegistryResult(name, error="cached version unavailable")
            else:
                assert isinstance(entry, RegistryCacheEntry)
                results[name] = RegistryResult(
                    name,
                    version=entry.version,
                    etag=entry.etag,
                )
        return results

    @staticmethod
    def _local_version_results(
        local_states: Mapping[str, PackageState],
    ) -> dict[str, RegistryResult]:
        return {
            name: RegistryResult(
                name,
                version=state.version if state.complete else None,
                error=None if state.complete and state.version else "local package unavailable",
            )
            for name, state in local_states.items()
        }

    @staticmethod
    def _merge_registry_results(
        primary: Mapping[str, RegistryResult],
        fallback: Mapping[str, RegistryResult],
    ) -> dict[str, RegistryResult]:
        results: dict[str, RegistryResult] = {}
        for name in set(primary) | set(fallback):
            candidate = primary.get(name)
            if candidate is not None and candidate.available:
                results[name] = candidate
                continue
            cached = fallback.get(name)
            results[name] = (
                cached
                if cached is not None and cached.available
                else candidate
                if candidate is not None
                else RegistryResult(name, error="version unavailable")
            )
        return results

    def _registry_cache_is_fresh(self, package_names: tuple[str, ...]) -> bool:
        if not package_names:
            return False
        now = self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        for name in package_names:
            entry: RegistryCacheEntry | None = self.state.registry.get(name)
            if not valid_registry_cache_entry(entry):
                return False
            assert isinstance(entry, RegistryCacheEntry)
            if not entry.checked_at:
                return False
            try:
                checked = datetime.fromisoformat(entry.checked_at)
            except ValueError:
                return False
            if checked.tzinfo is None:
                checked = checked.replace(tzinfo=UTC)
            age = now - checked.astimezone(UTC)
            if age < timedelta(0) or age > REGISTRY_CACHE_TTL:
                return False
        return True

    def _store_registry_results(
        self,
        results: Mapping[str, RegistryResult],
    ) -> None:
        successful = {
            name: result
            for name, result in results.items()
            if result.available
        }
        if self._cancel.is_set():
            return
        with self._state_lock:
            if self._cancel.is_set():
                return
            checked = self._now()
            self._registry_note = f"检查于 {checked.astimezone():%m-%d %H:%M}"
            if not all(name in successful for name in PACKAGE_LABELS):
                self._registry_note += " · 联网检查未完成"
            if successful:
                try:
                    self.state_store.update_registry(
                        self.state, successful, checked_at=checked.isoformat(),
                    )
                except (OSError, ValueError) as exc:
                    self._registry_note += " · 缓存保存失败，请检查目录权限"
                    self._record_exception("保存版本查询", exc)

    def _apply_decisions(
        self,
        local_states: dict[str, PackageState],
        decisions: Mapping[str, UpdateDecision],
        *, target: tuple[str, int] | None = None,
    ) -> tuple[list[str], list[str]]:
        if self.package_manager is None:
            raise RuntimeError("package manager is unavailable")
        changed: list[str] = []
        warnings: list[str] = []
        order = (PI_AGENT_PACKAGE.name, PIWEB_PACKAGE.name)
        for package_name in order:
            decision = decisions[package_name]
            label = PACKAGE_LABELS[package_name]
            if decision.action is UpdateAction.BLOCKED:
                raise RuntimeError(f"{label}：{decision.message}")
            if decision.action is UpdateAction.OFFLINE:
                warnings.append(f"{label}：无法联网检查更新，本次使用本地版本")
                continue
            if decision.action is UpdateAction.AHEAD:
                warnings.append(decision.message)
                continue
            if not decision.needs_install:
                continue
            if self._cancel.is_set():
                return changed, warnings

            verb = "安装" if decision.action is UpdateAction.INSTALL else "更新"
            detail = (
                f"{decision.local.version or '未安装'} → "
                f"{decision.latest_version or 'latest'}"
            )
            self._busy(f"{verb}组件")
            self._status(
                f"正在{verb} {label}",
                detail,
                "info",
            )
            # Check immediately before *each* write. A service may have
            # appeared during the registry query or an earlier npm install.
            blocked = self._update_blocker(target)
            if self._cancel.is_set():
                return changed, warnings
            if blocked:
                if not all(item.complete for item in local_states.values()):
                    raise RuntimeError(f"组件不完整，修复已暂停。{blocked}")
                warnings.append(f"已暂停组件更新。{blocked}")
                return changed, warnings
            # If npm raises after writing files, the old version is unverified.
            local_states[package_name] = PackageState(package_name, False)
            result = self.package_manager.install_exact(decision)
            local_states[package_name] = result.state
            self._package_versions(local_states)
            if result.success:
                changed.append(f"{label} {result.state.version}")
                self._log(f"{label} 已{verb}并校验 · {result.state.version}")
                continue
            if result.fallback_available and result.state.complete:
                warnings.append(
                    f"{label} 更新失败，继续使用 "
                    f"{result.state.version or '原有版本'}"
                )
                continue
            tail = display_text(result.output, 600)
            detail = result.error or "npm 安装失败"
            if tail:
                detail = f"{detail}；{tail}"
            raise RuntimeError(f"{label}：{detail}")
        return changed, warnings

    def _update_blocker(
        self, target: tuple[str, int] | None = None, *, manual: bool = False,
    ) -> str:
        """Protect every previously shared target until it is known idle."""
        if self._uncertain or self._active_url:
            return "请先核对并停止服务"
        attached = getattr(self.backend, "existing_service", False)
        attached_target = None
        snapshot = getattr(self.backend, "snapshot", None)
        if snapshot is not None:
            current = snapshot()
            if current.running or current.ready or current.existing_service:
                return f"{current.url} 仍在运行，请先停止服务"
            # A stale attachment may survive an external shutdown. Only a
            # confirmed idle endpoint can unblock updates in that case.
            if attached:
                attached_target = (current.host, current.port)
        elif attached or self.backend.is_running() or self.backend.is_ready():
            return "请先停止正在运行的服务"
        with self._settings_lock:
            configured = (self.settings.active_host, self.settings.active_port)
        targets = dict.fromkeys((
            *self._shared_targets, *self._idle_targets, attached_target,
            self._attempted_target, target, configured,
        ))
        self._idle_targets.clear()
        for endpoint in targets:
            if endpoint is None:
                continue
            if self._cancel.is_set():
                return "正在退出"
            reason = _port_problem(*endpoint)
            if not reason and manual and backend_api.is_piweb_ready(*endpoint):
                reason = "Pi Web 仍在运行，请先停止服务"
            if reason:
                return f"{build_url(*endpoint)} · {reason}"
            self._idle_targets.add(endpoint)
        return ""

    def _on_check_updates(self) -> None:
        """The UI dispatches this only after confirming the npm changes."""
        with self._operation("检查更新") as accepted:
            if not accepted:
                return
            if self._uncertain:
                self._status("服务状态待确认", "请先重新核对，再检查更新", "error")
                return
            if self._active_url:
                self._status("服务正在运行", "请先停止服务，再检查更新", "warning")
                return
            manager = self.package_manager
            if manager is None:
                self._status("环境未就绪", "请先启动服务以重新准备 Node.js 和 Git", "error")
                return
            # A detached external service may still be using these packages.
            blocked = self._update_blocker(manual=True)
            if self._cancel.is_set():
                return
            if blocked:
                self._status("更新已暂停", blocked, "warning")
                return
            self._new_check("手动检查")
            self._status("正在检查组件更新", "仅更新 Pi 和 Pi Web 两个 npm 包")
            local = manager.inspect_all()
            self._package_versions(local)
            completed, holder, _ = self._start_registry_probe(manager)
            if completed.wait(self._registry_timeout):
                results = self._probe_results(holder, local)
            else:
                results = self._registry_error_results(local, "registry check timed out")
            if self._cancel.is_set():
                return
            # Never use old version numbers instead of a failed manual query.
            self._store_registry_results(results)
            blocked = self._update_blocker(manual=True)
            if self._cancel.is_set():
                return
            if blocked:
                self._update_result(f"未应用更新 · {blocked}")
                self._status("更新已暂停", blocked, "warning")
                return
            warnings = self._apply_packages(local, results, manual=True)
            if self._cancel.is_set():
                return
            if warnings:
                self._status("组件检查有提示", "；".join(warnings), "warning")
            else:
                self._status("组件检查完成", self._install_note, "success")

    def _start_backend(
        self,
        host: str,
        port: int,
        *,
        open_browser: bool,
        warnings: list[str] | None = None,
    ) -> bool:
        runtime, entry, manager = self.runtime_info, self.piweb_entry, self.runtime_manager
        if self._cancel.is_set():
            return False
        if runtime is None or entry is None or manager is None:
            self._status("PiWeb 尚未准备完成", "请重新启动服务以检查环境", "warning")
            return False
        if not valid_host(host) or not valid_port(port):
            raise ValueError("请检查设置中的主机地址和端口")
        url = build_url(host, port)
        self._busy("启动服务", "正在等待 PiWeb 服务端口")
        self._status("正在启动 PiWeb", url)
        try:
            environment = manager.environment_for(runtime)
        except Exception:
            # Nothing has been submitted yet. A manual retry can safely
            # rediscover the runtime and repair an incomplete installation.
            self.piweb_entry = None
            raise
        with self._operation_lock:
            if self._cancel.is_set():
                return False
            self._service_id += 1
            generation = self._service_id
            self._attempted_url = url
            self._attempted_target = (host, port)
            # The backend snapshots these callbacks when it creates a reader.
            if hasattr(self.backend, "on_event"):
                self.backend.on_event = lambda event: self._on_backend_event(event, generation)
            if hasattr(self.backend, "on_output"):
                self.backend.on_output = lambda line: self._on_backend_output(line, generation)
        try:
            started = self.backend.start(
                runtime, entry, host, port, environment, extra_args=("--no-open",),
            )
            # Collect the full receipt before classifying the outcome. A
            # failure here is post-submission, not a failed preflight.
            if not isinstance(started, bool):
                raise RuntimeError("未收到明确的启动结果")
            if started:
                shared = bool(getattr(self.backend, "existing_service", False))
                actual_url = getattr(self.backend, "url", url)
                if not actual_url or actual_url.rstrip("/") != url.rstrip("/"):
                    raise RuntimeError("当前响应的地址与原请求不符")
        except Exception as exc:
            self._unconfirmed("启动", exc, generation)
            return False
        if self._cancel.is_set():
            self.backend.stop()
            return False
        with self._operation_lock:
            if self._cancel.is_set() or generation != self._service_id:
                return False
            if not started:
                self._service_id += 1
                self._service()
                reason = display_text(self.backend.last_error or "未能启动服务", 360)
                if "重试" not in reason:
                    reason = reason.rstrip("。") + "。请检查端口或查看后台命令行后重试"
                self._status("PiWeb 后端启动失败", reason, "error")
                return False
            self._service(actual_url, shared=shared)
            detail = "仅连接现有服务，断开不会停止它" if shared else self._active_url
            if warnings:
                detail += " · " + "；".join(warnings)
            self._status(
                "正在复用已有服务" if shared else "PiWeb 已就绪", detail,
                "warning" if warnings else "success",
            )
        if open_browser:
            self._open_browser(generation)
        return True

    def _unconfirmed(self, operation: str, error: Exception, generation: int) -> None:
        with self._operation_lock:
            if self._cancel.is_set() or generation != self._service_id:
                return
            self._service(uncertain=True)
            self._record_exception(operation, error)
            self._status(
                "服务状态待确认", f"{operation}结果不明，请重新核对。{display_text(error, 300)}",
                "error",
            )

    def _on_recheck(self) -> None:
        # A click from an obsolete view must never turn into a new command.
        with self._operation_lock:
            if not self._uncertain:
                return
            generation = self._service_id
        with self._operation("核对状态", generation=generation) as accepted:
            if accepted:
                self._recheck(generation)

    def _recheck(self, generation: int) -> backend_api.BackendSnapshot | None:
        actual = None
        try:
            snapshot = getattr(self.backend, "snapshot", None)
            if snapshot is not None:
                owner = self._owned_process
                if owner is not None and self.backend.url != self._attempted_url:
                    raise RuntimeError("当前响应的地址与原请求不符")
                actual = snapshot()
                running, ready = actual.running, actual.ready
                url = actual.url
                shared = actual.existing_service or (ready and actual.pid is None)
                if owner is not None and (running or ready) and (
                    not running or shared or not self._owns_current_process()
                    or owner.pid != actual.pid
                    or self._attempted_target != (actual.host, actual.port)
                ):
                    raise RuntimeError("后端进程身份已改变，请查看 launcher.log")
                if owner is None and running and not shared and url == self._attempted_url:
                    process = getattr(self.backend, "process", None)
                    if process is not None and process.pid == actual.pid:
                        with self._operation_lock:
                            if generation == self._service_id and self._owned_process is None:
                                self._owned_process = process
            else:
                running, ready = self.backend.is_running(), self.backend.is_ready()
                url = getattr(self.backend, "url", self._attempted_url)
                shared = getattr(self.backend, "existing_service", False) or not running
            if running and not ready:
                raise RuntimeError("进程仍在运行，端口暂未响应")
            if not ready and self._attempted_target:
                # An attached server can be alive but too slow for the HTTP
                # probe. Do not turn that result into permission to restart.
                reason = _port_problem(*self._attempted_target)
                if reason:
                    raise RuntimeError(f"{self._attempted_url} · {reason}")
            if ready and (not url or url != self._attempted_url):
                raise RuntimeError("当前响应的地址与原请求不符")
        except Exception as exc:
            self._unconfirmed("核对", exc, generation)
            return None
        with self._operation_lock:
            if self._cancel.is_set() or generation != self._service_id:
                return None
            if ready:
                self._service(url, shared=shared)
                self._status("正在复用已有服务" if shared else "PiWeb 已就绪", url, "success")
                return actual
            self._service_id += 1
            self._service()
            self._status("已核对，服务未运行", "可以手动启动")
            return None

    def _on_toggle_service(self, host: str, port: int, should_run: bool) -> None:
        with self._operation_lock:
            generation = self._service_id
            recheck = self._uncertain
        if recheck and should_run:
            self._on_recheck()
            return
        if not should_run and not recheck and not self._active_url:
            return
        if should_run and self.piweb_entry is None:
            # Retry environment preparation after a failed first launch.
            self._bootstrap(propagate=False, manual_target=(host, port))
            return
        action = "启动服务" if should_run else "停止服务"
        with self._operation(action, generation=generation) as accepted:
            if not accepted or generation != self._service_id:
                return
            if should_run:
                if not self._active_url and not self._uncertain:
                    self._start_backend(host, port, open_browser=False)
            elif self._active_url or self._uncertain:
                shared = self._shared
                self._busy("断开连接" if shared else "停止服务")
                try:
                    check_owner = self._uncertain or self._owned_process is not None
                    if check_owner and not self._owns_current_process():
                        raise RuntimeError("无法确认原进程身份，未发送停止命令")
                    # BackendManager.stop clears an existing connection without
                    # terminating a process. Never use the edited target or a PID.
                    self.backend.stop()
                    if not shared and self.backend.is_running():
                        raise RuntimeError("后端进程尚未退出")
                except Exception as exc:
                    self._unconfirmed("停止", exc, generation)
                    return
                with self._operation_lock:
                    if self._cancel.is_set() or generation != self._service_id:
                        return
                    self._service_id += 1
                    self._service()
                    if shared:
                        self._status("已断开连接", "外部服务未停止")
                    else:
                        self._status("PiWeb 已停止")

    def _save_settings(self, **changes: Any) -> None:
        with self._settings_lock:
            if self._settings_error:
                raise ValueError(display_text(self._settings_error))
            settings = replace(self.settings, **changes)
            if settings == self.settings:
                return
            try:
                self.settings_store.save(settings)
            except Exception as exc:
                self._record_exception("保存设置", exc)
                detail = f"设置未保存，请检查 settings.json 和目录权限后重试。{display_text(exc, 260)}"
                self._status("保存设置失败", detail, "error")
                # The synchronous UI callback must see the failure and roll back.
                raise ValueError(detail) from exc
            self.settings = settings
            with self._operation_lock:
                if self._error_title == "保存设置失败":
                    self._error_title = ""
                    self._workbench(error="")
                    self._status("设置已保存")

    def _on_theme_changed(self, theme: str) -> None:
        if theme not in ("light", "dark"):
            raise ValueError("不支持的主题")
        self._save_settings(theme=theme)
        self._workbench(theme=theme)

    def _on_auto_update_changed(self, enabled: bool) -> None:
        self._save_settings(auto_update=bool(enabled))
        self._log("自动更新已开启，下次启动时生效" if enabled else "自动更新已关闭，下次启动时生效")

    def _on_target_changed(self, host: str, port: int, use_custom: bool) -> None:
        if not valid_host(host) or not valid_port(port):
            raise ValueError("请填写有效的主机名或 IP 地址和 1 至 65535 的端口")
        self._save_settings(host=host.strip(), port=int(port), use_custom_target=bool(use_custom))

    def _open_browser(
        self, generation: int, *, recovered: backend_api.BackendSnapshot | None = None,
    ) -> bool:
        if self._cancel.is_set() or generation != self._service_id or not self._active_url:
            return False
        try:
            if recovered is None:
                opened = self.backend.open_web()
            else:
                # The explicit recovery click already obtained a fresh HTTP
                # snapshot. Never re-resolve a possibly different service.
                if (
                    recovered.url != self._active_url or recovered.url != self.backend.url
                    or not self._owns_current_process()
                ):
                    self._unconfirmed("核对", RuntimeError("后端进程或地址已改变"), generation)
                    return False
                if generation != self._service_id or self._cancel.is_set():
                    return False
                opened = webbrowser.open(recovered.url, new=2)
            if not opened:
                if self._cancel.is_set():
                    return False
                raise OSError("浏览器未响应")
            return True
        except Exception as exc:
            with self._operation_lock:
                if not self._cancel.is_set() and generation == self._service_id:
                    self._status(
                        "打开网页失败", f"请手动访问 {self._active_url}。{display_text(exc, 200)}",
                        "warning",
                    )
            return False

    def _on_open_web(self) -> None:
        generation = self._service_id
        with self._operation("打开网页", generation=generation) as accepted:
            if not accepted:
                return
            recovered = None
            if self._uncertain:
                owner = self._owned_process
                if owner is None:
                    self._status("服务状态待确认", "请先重新核对", "error")
                    return
                recovered = self._recheck(generation)
                if recovered is None or owner is not self._owned_process:
                    return
            if not self._active_url:
                self._status("PiWeb 尚未运行", "请先启动服务", "warning")
                return
            try:
                ready = recovered.ready if recovered is not None else self.backend.is_ready()
            except Exception as exc:
                self._unconfirmed("连接", exc, generation)
                return
            if ready and self._active_url and not self._cancel.is_set():
                if self._open_browser(generation, recovered=recovered):
                    with self._operation_lock:
                        if not self._cancel.is_set() and generation == self._service_id:
                            self._status(
                                "正在复用已有服务" if self._shared else "PiWeb 已就绪",
                                f"已请求浏览器打开 {self._active_url}", "success",
                            )
            elif self._active_url:
                self._unconfirmed("连接", RuntimeError("端口暂未响应"), generation)

    def _on_open_log(self) -> None:
        if self._cancel.is_set():
            return
        try:
            self.backend.open_log()
        except OSError as exc:
            self._status("无法打开后台命令行", f"请检查 PowerShell。{display_text(exc)}", "warning")

    def _runtime_status(self, message: str) -> None:
        if not self._cancel.is_set():
            self._status(message)

    def _on_backend_output(self, line: str, generation: int | None = None) -> None:
        with self._operation_lock:
            if self._cancel.is_set() or (generation is not None and generation != self._service_id):
                return
            clean = display_text(line)
            if clean:
                self.window.append_backend_output(clean)

    def _on_backend_event(self, event: BackendEvent, generation: int | None = None) -> None:
        with self._operation_lock:
            if self._cancel.is_set() or (generation is not None and generation != self._service_id):
                return
            if event.kind == "failed":
                if self._shared:
                    return
                self._service_id += 1
                self._service()
                reason = display_text(f"{event.message} {event.detail or ''}", 360)
                self._status(
                    "PiWeb 后端异常退出",
                    f"{reason}。请查看后台命令行后重新启动",
                    "error",
                )
            elif (
                event.kind not in {"starting", "ready", "existing", "stopped"}
                or threading.current_thread() is not self._operation_thread
            ):
                # The synchronous start/stop path already publishes these
                # milestones. Keep warnings, errors and asynchronous events.
                self._log(f"{event.message} {event.detail or ''}")

    def _record_exception(self, context: str, error: BaseException) -> None:
        with self._log_lock:
            self._write_exception(context, error)

    def _write_exception(self, context: str, error: BaseException) -> None:
        path = self.data_root / "launcher.log"
        try:
            if path.exists() and path.stat().st_size > 1024 * 1024:
                backup = path.with_suffix(".log.1")
                os.replace(path, backup)
            with path.open("a", encoding="utf-8", errors="replace") as stream:
                stream.write(
                    f"\n[{datetime.now(UTC).isoformat()}] {context}: {display_text(error)}\n"
                )
                for frame in traceback.extract_tb(error.__traceback__, limit=-12):
                    stream.write(f"  {Path(frame.filename).name}:{frame.lineno} in {frame.name}\n")
        except OSError:
            pass


def _show_fatal_error(message: str) -> None:
    if os.name != "nt":
        return
    import ctypes

    ctypes.windll.user32.MessageBoxW(
        None,
        message,
        "PiWeb Launcher",
        0x00000010,
    )


def _preflight_smoke_test() -> int:
    """Read-only packaged-app diagnostic used by build verification."""

    manager = RuntimeManager(Path(sys.executable).parent, state={})
    node = manager.resolve_node()
    git = manager.resolve_git()
    if (
        node.node_exe is None
        or node.npm_cmd is None
        or git.git_exe is None
        or git.bash_exe is None
    ):
        return 2
    packages = PackageManager(
        node.npm_cmd,
        node_exe=node.node_exe,
        npm_prefix=node.npm_prefix,
        environ=manager.environment_for(
            RuntimeInfo(
                node_exe=node.node_exe,
                npm_cmd=node.npm_cmd,
                npx_cmd=node.npx_cmd,
                npm_prefix=node.npm_prefix,
                node_version=node.node_version,
                git_exe=git.git_exe,
                bash_exe=git.bash_exe,
                git_version=git.git_version,
            )
        ),
    )
    local = packages.inspect_all()
    latest = packages.check_latest(timeout=REGISTRY_TIMEOUT_SECONDS)
    decisions = packages.plan(local, latest)
    return 0 if all(decision.can_launch for decision in decisions.values()) else 3


def main() -> int:
    try:
        if os.environ.get("PIWEB_LAUNCHER_PREFLIGHT_TEST") == "1":
            return _preflight_smoke_test()
        if os.environ.get("PIWEB_LAUNCHER_UI_PREVIEW") == "1":
            preview_auto_update = (
                os.environ.get("PIWEB_LAUNCHER_UI_PREVIEW_AUTO_UPDATE", "1")
                != "0"
            )
            window = ModernPiWebWindow(
                handlers=WindowHandlers(),
                auto_update=preview_auto_update,
            )
            preview_state = os.environ.get(
                "PIWEB_LAUNCHER_UI_PREVIEW_STATE",
                "success",
            ).strip().lower()
            if preview_state == "starting":
                window.set_status(
                    "正在启动 PiWeb",
                    "正在等待 PiWeb 服务端口",
                    "info",
                )
                window.set_busy(True, "正在等待 PiWeb 服务端口")
            elif preview_state == "error":
                window.set_status(
                    "PiWeb 后端启动失败",
                    "无法连接服务端口，请查看后台命令行",
                    "error",
                )
                window.set_service_state(False)
            elif preview_state == "stopped":
                window.set_status(
                    "PiWeb 已停止",
                    "PiWeb 后台服务尚未启动",
                    "info",
                )
                window.set_service_state(False)
            elif preview_state == "custom":
                window.set_active_target("127.0.0.1", 41000, True)
                window.set_status(
                    "PiWeb 已就绪",
                    "指定地址与所有显示位置已联动",
                    "success",
                )
                window.set_service_state(True)
            else:
                window.set_status(
                    "正在复用已有服务",
                    "端口已有服务在运行，未重复启动",
                    "success",
                )
                window.set_service_state(True)
            duration = max(
                0.35,
                float(os.environ.get("PIWEB_LAUNCHER_UI_PREVIEW_SECONDS", "8")),
            )
            timer = threading.Timer(duration, window.close)
            timer.daemon = True
            timer.start()
            return window.run()
        if os.environ.get("PIWEB_LAUNCHER_SMOKE_TEST") == "1":
            window = ModernPiWebWindow(handlers=WindowHandlers())
            timer = threading.Timer(0.35, window.close)
            timer.daemon = True
            timer.start()
            return window.run()
        return PiWebApplication().run()
    except Exception as exc:
        _show_fatal_error(display_text(exc))
        return 1
