"""Top-level orchestration for the PiWeb Windows launcher."""

from __future__ import annotations

import os
import sys
import threading
import time
import traceback
import webbrowser
from concurrent.futures.thread import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping

from .backend import BackendEvent, BackendManager, build_url, is_tcp_ready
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
from .settings import LauncherSettings, SettingsStore
from .state import StateStore, valid_registry_cache_entry
from .ui import ModernPiWebWindow, WindowHandlers


MUTEX_NAME = r"Local\PiWebLauncher.Update.v2"
REGISTRY_TIMEOUT_SECONDS = 3.0
REGISTRY_FAST_WAIT_SECONDS = 0.8
REGISTRY_CACHE_TTL = timedelta(hours=6)
SHUTDOWN_JOIN_SECONDS = 12.0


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
        self._runtime_factory = runtime_factory
        self._package_factory = package_factory
        self._mutex = mutex or NamedMutex(MUTEX_NAME)
        self._mutex_owned = False
        self._cancel = threading.Event()
        self._operation_lock = threading.RLock()
        self._settings_lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._shutdown_lock = threading.RLock()
        self._shutdown_waited = False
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
        handlers = WindowHandlers(
            on_toggle_service=self._on_toggle_service,
            on_auto_update_changed=self._on_auto_update_changed,
            on_target_changed=self._on_target_changed,
            on_open_web=self._on_open_web,
            on_open_log=self._on_open_log,
            on_exit=self.shutdown,
        )
        self.window = window_factory(
            handlers=handlers,
            host=self.settings.host,
            port=self.settings.port,
            use_custom_target=self.settings.use_custom_target,
            auto_update=self.settings.auto_update,
        )

    def run(self) -> int:
        """Acquire the update lock, bootstrap in the background and run the UI."""

        try:
            if not self._mutex.acquire():
                target_url = build_url(
                    self.settings.active_host,
                    self.settings.active_port,
                )
                if is_tcp_ready(
                    self.settings.active_host,
                    self.settings.active_port,
                ):
                    webbrowser.open(target_url, new=2)
                self.window.close()
                return 0
            self._mutex_owned = True
            self._bootstrap_thread = threading.Thread(
                target=self._bootstrap_guarded,
                name="piweb-bootstrap",
                daemon=True,
            )
            self._bootstrap_thread.start()
            return self.window.run()
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        with self._shutdown_lock:
            self._cancel.set()
            self.backend.close()
            bootstrap = self._bootstrap_thread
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
        try:
            self._bootstrap()
        except Exception as exc:
            if self._cancel.is_set():
                return
            self._record_exception("bootstrap", exc)
            self.window.set_busy(False)
            self.window.set_service_state(False)
            self.window.set_status("PiWeb 启动失败", str(exc), "error")

    def _bootstrap(self) -> None:
        with self._operation_lock:
            with self._settings_lock:
                auto_update = bool(self.settings.auto_update)
            busy_detail = (
                "正在并行检查运行环境和软件更新"
                if auto_update
                else "自动更新已关闭，正在使用本地快速路径"
            )
            self.window.set_busy(True, busy_detail)
            self.window.set_status(
                "正在检查 PiWeb 环境",
                busy_detail,
                "info",
            )
            self.runtime_manager = self._runtime_factory(
                launcher_dir=Path(sys.executable).parent,
                state=self.state,
                state_saver=self.state_store.save,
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

            latest_results = self._select_registry_results(
                manager=self.package_manager,
                local_states=local_states,
                auto_update=auto_update,
                cache_fresh=cache_fresh,
                registry_probe=registry_probe,
            )
            decisions = self.package_manager.plan(local_states, latest_results)
            local_states, warnings = self._apply_decisions(
                local_states,
                decisions,
            )
            if self._cancel.is_set():
                return

            piweb_state = local_states.get(PIWEB_PACKAGE.name)
            if (
                piweb_state is None
                or not piweb_state.complete
                or piweb_state.entry_path is None
            ):
                reason = piweb_state.reason if piweb_state is not None else "未找到"
                raise RuntimeError(f"PiWeb 安装不可用：{reason}")

            self.package_states = local_states
            self.piweb_entry = piweb_state.entry_path
            self.state.npm_prefix = str(self.package_manager.npm_prefix)
            self.state.packages = {
                name: state.version
                for name, state in local_states.items()
                if state.complete and state.version is not None
            }
            self.state.verified_at = self._now().isoformat()
            with self._state_lock:
                self.state_store.save(self.state)

            runtime_warnings = list(runtime.warnings)
            if runtime.path_changed:
                runtime_warnings.append(
                    "Node.js 已加入用户 PATH；已打开的终端需重新打开"
                )
            warnings.extend(runtime_warnings)
            with self._settings_lock:
                start_host = self.settings.active_host
                start_port = self.settings.active_port
            self.window.set_busy(False)
            self._start_backend(
                start_host,
                start_port,
                open_browser=True,
                warnings=warnings,
            )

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
            self.window.set_status(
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

        def finish() -> None:
            completed.wait()
            if self._cancel.is_set():
                return
            results = self._probe_results(holder, snapshot)
            self._store_registry_results(results)
            decisions = manager.plan(snapshot, results)
            update_names = [
                decision.package_name
                for decision in decisions.values()
                if decision.action is UpdateAction.UPDATE
            ]
            with self._settings_lock:
                still_enabled = bool(self.settings.auto_update)
            if (
                update_names
                and still_enabled
                and not self._cancel.is_set()
                and self.backend.is_ready()
            ):
                self.window.set_status(
                    "发现 PiWeb 新版本",
                    "将在下次启动时自动更新",
                    "warning",
                )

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
        if not successful:
            return
        if self._cancel.is_set():
            return
        with self._state_lock:
            if self._cancel.is_set():
                return
            self.state_store.update_registry(
                self.state,
                successful,
                checked_at=self._now().isoformat(),
            )

    def _apply_decisions(
        self,
        local_states: dict[str, PackageState],
        decisions: Mapping[str, UpdateDecision],
    ) -> tuple[dict[str, PackageState], list[str]]:
        if self.package_manager is None:
            raise RuntimeError("package manager is unavailable")
        warnings: list[str] = []
        order = (PI_AGENT_PACKAGE.name, PIWEB_PACKAGE.name)
        for package_name in order:
            decision = decisions[package_name]
            if decision.action is UpdateAction.BLOCKED:
                raise RuntimeError(f"{package_name}：{decision.message}")
            if decision.action is UpdateAction.OFFLINE:
                warnings.append(f"{package_name}：无法联网检查更新，使用本地版本")
                continue
            if decision.action is UpdateAction.AHEAD:
                warnings.append(decision.message)
                continue
            if not decision.needs_install:
                continue
            if self._cancel.is_set():
                return local_states, warnings

            verb = "安装" if decision.action is UpdateAction.INSTALL else "更新"
            detail = (
                f"{decision.local.version or '未安装'} → "
                f"{decision.latest_version or 'latest'}"
            )
            self.window.set_status(
                f"正在{verb} {package_name}",
                detail,
                "info",
            )
            result = self.package_manager.install_exact(decision)
            local_states[package_name] = result.state
            if result.success:
                continue
            if result.fallback_available and result.state.complete:
                warnings.append(
                    f"{package_name} 更新失败，继续使用 "
                    f"{result.state.version or '原有版本'}"
                )
                continue
            tail = result.output[-800:].strip()
            detail = result.error or "npm 安装失败"
            if tail:
                detail = f"{detail}；{tail}"
            raise RuntimeError(f"{package_name}：{detail}")
        return local_states, warnings

    def _start_backend(
        self,
        host: str,
        port: int,
        *,
        open_browser: bool,
        warnings: list[str] | None = None,
    ) -> bool:
        runtime = self.runtime_info
        entry = self.piweb_entry
        manager = self.runtime_manager
        if runtime is None or entry is None or manager is None:
            self.window.set_status(
                "PiWeb 尚未准备完成",
                "请等待环境检查结束",
                "warning",
            )
            return False
        if self._cancel.is_set():
            return False
        self.window.set_busy(True, "正在等待 PiWeb 服务端口")
        self.window.set_status(
            "正在启动 PiWeb",
            build_url(host, port),
            "info",
        )
        environment = manager.environment_for(runtime)
        started = self.backend.start(
            runtime,
            entry,
            host,
            port,
            environment,
            extra_args=("--no-open",),
        )
        if self._cancel.is_set():
            self.backend.stop()
            return False
        self.window.set_busy(False)
        self.window.set_service_state(started)
        if not started:
            self.window.set_status(
                "PiWeb 后端启动失败",
                self.backend.last_error or "请查看后端日志",
                "error",
            )
            return False
        detail_parts = [
            f"Node {runtime.node_version or 'unknown'}",
            f"PiWeb {self.package_states.get(PIWEB_PACKAGE.name, PackageState('', False)).version or 'unknown'}",
        ]
        if warnings:
            detail_parts.append("；".join(warnings))
        self.window.set_status(
            "PiWeb 已就绪",
            " · ".join(detail_parts),
            "warning" if warnings else "success",
        )
        if open_browser:
            self.backend.open_web()
        return True

    def _on_toggle_service(self, host: str, port: int, should_run: bool) -> None:
        with self._operation_lock:
            if should_run:
                self._start_backend(host, port, open_browser=False)
            else:
                self.window.set_busy(True, "正在停止 PiWeb")
                self.backend.stop()
                self.window.set_busy(False)
                self.window.set_service_state(False)
                self.window.set_status("PiWeb 已停止", "", "info")

    def _on_auto_update_changed(self, enabled: bool) -> None:
        with self._settings_lock:
            settings = LauncherSettings(
                host=self.settings.host,
                port=self.settings.port,
                use_custom_target=self.settings.use_custom_target,
                auto_update=bool(enabled),
            )
            self.settings_store.save(settings)
            self.settings = settings
        if self.backend.is_ready():
            self.window.set_status(
                "自动更新已开启" if enabled else "自动更新已关闭",
                "将在下次启动时生效",
                "success" if enabled else "warning",
            )

    def _on_target_changed(self, host: str, port: int, use_custom: bool) -> None:
        with self._settings_lock:
            settings = LauncherSettings(
                host=host,
                port=port,
                use_custom_target=use_custom,
                auto_update=self.settings.auto_update,
            )
            self.settings_store.save(settings)
            self.settings = settings

    def _on_open_web(self) -> None:
        if self.backend.is_ready():
            self.backend.open_web()
        else:
            self.window.set_status(
                "PiWeb 尚未运行",
                "请先启动服务",
                "warning",
            )

    def _on_open_log(self) -> None:
        try:
            self.backend.open_log()
        except OSError as exc:
            self.window.set_status("无法打开后台命令行", str(exc), "error")

    def _runtime_status(self, message: str) -> None:
        self.window.set_status(message, "", "info")

    def _on_backend_output(self, line: str) -> None:
        self.window.append_backend_output(line)

    def _on_backend_event(self, event: BackendEvent) -> None:
        if event.kind in {"ready", "existing"}:
            self.window.set_service_state(True)
        elif event.kind in {"stopped", "failed"}:
            self.window.set_service_state(False)

    def _record_exception(self, context: str, error: BaseException) -> None:
        path = self.data_root / "launcher.log"
        try:
            if path.exists() and path.stat().st_size > 1024 * 1024:
                backup = path.with_suffix(".log.1")
                os.replace(path, backup)
            with path.open("a", encoding="utf-8", errors="replace") as stream:
                stream.write(
                    f"\n[{datetime.now(UTC).isoformat()}] {context}: {error}\n"
                )
                stream.write("".join(traceback.format_exception(error)))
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
        _show_fatal_error(str(exc))
        return 1
