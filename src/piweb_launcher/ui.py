"""Thread-safe controller bridge for the native PiWeb launcher."""
from __future__ import annotations

import ctypes
import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

from .backend import build_url
from .models import StatusEvent, StatusLevel
from .settings import valid_host, valid_port

from .ui_controls import CHANNELS, Stream
from .ui_host import NativeHost, WM_MOUSEWHEEL
from .ui_native import (
    _api, EN_CHANGE, SW_MINIMIZE, SW_SHOW, TARGET_SAVE_DEBOUNCE_MS,
    TARGET_SAVE_TIMER_ID, WM_APP_DISPATCH, WM_COMMAND, WM_MOUSELEAVE,
    WM_KEYDOWN, copy_text,
)
from .ui_workbench import State

VERSION_KEYS = ("node_version", "git_version", "pi_version", "web_version")
_TIMESTAMPED_EVENT = re.compile(r"^\[(\d{2}:\d{2}:\d{2})\] (.*)$")
DEFAULT_HOST = "localhost"
DEFAULT_PORT = 30141
_SERVICE_CALLBACKS = frozenset({"on_toggle_service", "on_recheck", "on_open_web", "on_check_updates"})
_SERVICE_FIELDS = frozenset({"active_url", "shared", "uncertain", "can_stop_owned"})
_SERVICE_BUTTONS = frozenset({"service", "stop_owned", "verify", "web"})


def _display_url(host: str, port: int) -> str:
    # Use the same loopback address as the browser for wildcard binds.
    return build_url(host, port) + "/"


def _valid_edit_port(value: str) -> bool:
    # int() alone also accepts signs and separators pasted into an EDIT.
    return value.isdecimal() and valid_port(value)


@dataclass(slots=True)
class WindowHandlers:
    """Callbacks invoked by user actions.

    Long-running service and utility callbacks are dispatched on daemon worker
    threads. Setting callbacks run synchronously. on_exit signals immediate
    cancellation before the final settings flush. The controller performs
    blocking cleanup after the message loop returns.
    """

    on_toggle_service: Callable[[str, int, bool], Any] | None = None
    on_auto_update_changed: Callable[[bool], Any] | None = None
    on_target_changed: Callable[[str, int, bool], Any] | None = None
    on_open_web: Callable[[], Any] | None = None
    on_open_log: Callable[[], Any] | None = None
    on_exit: Callable[[], Any] | None = None
    on_theme_changed: Callable[[str], None] | None = None
    on_check_updates: Callable[[], None] | None = None
    on_recheck: Callable[[], None] | None = None


class ModernPiWebWindow(NativeHost):
    """All controller changes and HWND operations meet on the window thread."""
    _preview = False
    _state = None
    _posted_service_revision = _applied_service_revision = 0

    def __init__(
        self,
        handlers: WindowHandlers | Mapping[str, Callable[..., Any]] | object | None = None,
        *,
        callbacks: Mapping[str, Callable[..., Any]] | None = None,
        title: str = "PiWeb",
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        use_custom_target: bool = False,
        auto_update: bool = True,
    ) -> None:
        if not valid_host(host) or not valid_port(port):
            raise ValueError("invalid initial PiWeb target")
        self._handlers = handlers or WindowHandlers()
        self._callbacks = dict(callbacks or {})
        self.title = title
        self.hwnd: wintypes.HWND | None = None
        self._host_edit: wintypes.HWND | None = None
        self._port_edit: wintypes.HWND | None = None
        self._status = "正在准备 PiWeb"
        self._detail = "首次启动可能需要准备运行环境"
        self._level = "info"
        self._service_running = False
        self._service_state_known = False
        self._busy = False
        self._auto_update = bool(auto_update)
        self._use_custom_target = bool(use_custom_target)
        self._target_host = host.strip()
        self._target_port = int(port)
        self._last_notified_target = (
            self._target_host,
            self._target_port,
            self._use_custom_target,
        )
        self._suppress_target_notifications = False
        self._target_save_timer_active = False
        self._hover: str | None = None
        self._pressed: str | None = None
        self._return_focus: str | None = None
        self._tracking_mouse = False

        self._closing = False
        self._exit_called = False
        self._state = State()
        self._streams = {key: Stream() for key in CHANNELS}
        self._recent = deque(maxlen=3)
        self._preview = os.environ.get("PIWEB_LAUNCHER_UI_PREVIEW") == "1"
        self._inflight = set()
        self._last_dispatch = {}
        self._ui_thread_id = threading.get_ident()
        self._state_lock = threading.Lock()
        self._pending = deque()
        self._queued_output = {key: Stream() for key in CHANNELS}
        self._last_ui_error: str | None = None
        self._create_window()

    def run(self) -> int:
        """Show the window and run its message loop on the creating thread."""

        if self.hwnd is None:
            raise RuntimeError("window has already been destroyed")
        self._ui_thread_id = threading.get_ident()
        api = _api()
        if self._preview:
            from .ui_preview import populate
            populate(self)
        self._drain_pending()
        api.user32.ShowWindow(self.hwnd, SW_SHOW)
        api.user32.UpdateWindow(self.hwnd)
        message = wintypes.MSG()
        while True:
            result = api.user32.GetMessageW(ctypes.byref(message), None, 0, 0)
            if result == 0:
                return int(message.wParam)
            if result == -1:
                raise ctypes.WinError(ctypes.get_last_error())
            if message.message == WM_KEYDOWN and self._key(message.wParam, bool(message.lParam & 1 << 30)):
                continue
            api.user32.TranslateMessage(ctypes.byref(message))
            api.user32.DispatchMessageW(ctypes.byref(message))
            scroll_key = message.message == WM_KEYDOWN and 0x21 <= message.wParam <= 0x28
            if (message.hWnd in self._editors.handles.values() and
                    (scroll_key or message.message in (WM_MOUSEWHEEL, 0x115))):
                self._on_scrolled()

    def set_status(
        self,
        text: str | StatusEvent,
        detail: str = "",
        level: str | StatusLevel = "info",
    ) -> None:
        """Set the primary and secondary status text from any thread."""

        if isinstance(text, StatusEvent):
            event = text
            text = event.message
            detail = event.detail or ""
            level = event.level
        normalized_level = (
            level.value if isinstance(level, StatusLevel) else str(level).lower()
        )
        if normalized_level == "normal":
            normalized_level = "info"
        if normalized_level not in {"info", "success", "warning", "error"}:
            normalized_level = "info"
        self._post("status", str(text), str(detail), normalized_level)

    def set_service_state(
        self,
        running: bool,
        *,
        detail: str | None = None,
    ) -> None:
        self._post("service", bool(running), detail)

    def set_active_target(
        self,
        host: str,
        port: int,
        use_custom_target: bool | None = None,
    ) -> None:
        if not valid_host(host) or not valid_port(port):
            raise ValueError("invalid PiWeb target")
        custom = self._use_custom_target if use_custom_target is None else bool(
            use_custom_target
        )
        self._post("target", host.strip(), int(port), custom)

    def set_auto_update(self, enabled: bool) -> None:
        """Update the displayed automatic-update preference from any thread."""

        self._post("auto_update", bool(enabled))

    def set_busy(self, busy: bool, detail: str | None = None) -> None:
        self._post("busy", bool(busy), detail)

    def set_workbench(self, **changes) -> None:
        self._post("workbench", changes)

    def append_backend_output(self, line: str) -> None:
        self._post("backend", str(line))

    def append_launcher_output(self, text: str) -> None:
        self._post("launcher", str(text))

    def get_target(self) -> tuple[str, int, bool]:
        """Return the current edited target.

        This method is intended for UI-thread callbacks.  Worker code should
        use the values supplied to action handlers.
        """

        host = self._read_text(self._host_edit).strip() or self._target_host
        port_text = self._read_text(self._port_edit).strip()
        try:
            port = int(port_text)
        except ValueError:
            port = self._target_port
        return host, port, self._use_custom_target

    def close(self) -> None:
        """Controller-requested shutdown, including the preview and smoke timers."""
        self._post("close")

    destroy = close

    def minimize(self) -> None:
        self._post("minimize")

    def _post(self, action, *values):
        with self._state_lock:
            if self._closing or not self.hwnd:
                return
            notify = not self._pending
            if action in CHANNELS:
                stream = self._queued_output[action]
                empty = not stream.rows
                stream.extend(values[0])
                if not stream.rows:
                    return
                if empty:
                    self._pending.append((action, ()))
            else:
                # Invalidate delayed actions as soon as a service snapshot is
                # posted, even if its window message hasn't been drained yet.
                if action == "service" or (
                    action == "workbench" and not _SERVICE_FIELDS.isdisjoint(values[0])
                ):
                    self._posted_service_revision += 1
                self._pending.append((action, values))
            hwnd = self.hwnd
        if threading.get_ident() == self._ui_thread_id:
            self._drain_pending()
        elif notify:
            _api().user32.PostMessageW(hwnd, WM_APP_DISPATCH, 0, 0)

    def _drain_pending(self):
        with self._state_lock:
            batch, self._pending = self._pending, deque()
            output, self._queued_output = self._queued_output, {key: Stream() for key in CHANNELS}
            revision = self._posted_service_revision
        if revision != self._applied_service_revision:
            self._applied_service_revision = revision
            # Start and stop share a control ID. A held key or a press on an
            # old service must not activate its replacement on release.
            if self._pressed in _SERVICE_BUTTONS or self._pressed == "confirm":
                self._pressed = None
            if self._focus in _SERVICE_BUTTONS:
                self._focus = None
            if self._return_focus in _SERVICE_BUTTONS:
                self._return_focus = None
            if self._focus == "confirm":
                self._focus = "cancel"
        s = self._state
        for action, values in batch:
            if action in CHANNELS:
                pending = output[action]
                visible = s.page == "logs" and s.log == action and not s.modal
                stream = self._streams[action]
                stream.extend(pending.text, visible)
                stream.clipped |= pending.clipped
                if action == "launcher":
                    for line in list(pending.rows)[-3:]:
                        # Keep the full line in Logs. In Recent activity use
                        # the controller timestamp in the dedicated column.
                        stamp = _TIMESTAMPED_EVENT.match(line)
                        if stamp:
                            self._recent.appendleft(stamp.groups())
                        else:
                            self._recent.appendleft((time.strftime("%H:%M:%S"), line))
            elif action == "status":
                self._status, self._detail, self._level = values
            elif action in ("service", "busy"):
                if action == "service":
                    self._service_running, self._service_state_known = values[0], True
                    # Ownership evidence is scoped to one controller snapshot.
                    s.can_stop_owned = False
                    if not values[0]:
                        s.active_url, s.shared = "", False
                else:
                    self._busy = values[0]
                if values[1] is not None:
                    self._detail = str(values[1])
            elif action == "target":
                self._target_host, self._target_port, self._use_custom_target = values
                self._last_notified_target = values
                self._stop_target_save_timer()
                self._set_fields(*values[:2])
            elif action == "auto_update":
                self._auto_update = values[0]
            elif action == "workbench":
                delta = values[0]
                if delta.get("theme") in ("light", "dark"):
                    s.dark = delta["theme"] == "dark"
                if "busy" in delta:
                    self._busy = bool(delta["busy"])
                for key in (*_SERVICE_FIELDS, "operation", "error"):
                    if key in delta:
                        setattr(s, key, delta[key])
                if not s.uncertain or s.shared:
                    s.can_stop_owned = False
                s.versions = tuple(delta.get(k, value) for k, value in zip(VERSION_KEYS, s.versions))
                s.summary = delta.get("update_summary", s.summary)
            elif action == "done":
                self._inflight.discard(values[0])
            elif action == "minimize":
                _api().user32.ShowWindow(self.hwnd, SW_MINIMIZE)
            elif action == "close":
                self._begin_close()
                return
        if (batch and self._layout and s.page != "logs" and
                all(key == "backend" or (key == "launcher" and s.page != "service")
                    for key, _ in batch)):
            # Backend output has no visual effect outside Logs except its
            # unread counter. Avoid a full window repaint for every line.
            previous = sum(s.unread)
            self._sync_state()
            if min(100, previous) != min(100, sum(s.unread)) or self._hover == "page_logs":
                self._invalidate_hit("page_logs")
        elif batch:
            self._invalidate()

    def _sync_state(self):
        s = self._state
        s.status, s.detail, s.level = self._status, self._detail, self._level
        s.running, s.known = self._service_running, self._service_state_known
        s.busy = self._busy or not self._inflight.isdisjoint(_SERVICE_CALLBACKS)
        s.custom, s.auto_update = self._use_custom_target, self._auto_update
        s.can_check = self._preview or bool(self._handler("on_check_updates"))
        s.can_recheck = self._preview or bool(self._handler("on_recheck"))
        s.invalid_host = s.custom and not valid_host(self._read_text(self._host_edit).strip())
        s.invalid_port = s.custom and not _valid_edit_port(self._read_text(self._port_edit).strip())
        s.validation = ("请输入有效的主机名或 IP 地址，不含协议和路径。" if s.invalid_host else
                        "端口应为 1 到 65535 的整数。" if s.invalid_port else "")
        s.target_url = "" if s.validation else _display_url(self._effective_host(), self._effective_port())
        stream = self._streams[s.log]
        s.recent = tuple(self._recent)
        if s.page == "logs" and stream.following and not s.modal:
            stream.unread = 0
        s.has_log, s.clipped = bool(stream.rows), stream.clipped
        s.unread = tuple(self._streams[key].unread for key in CHANNELS)
        s.following = stream.following

    def _set_fields(self, host, port):
        self._suppress_target_notifications = True
        try:
            self._write_text(self._host_edit, host)
            self._write_text(self._port_edit, str(port))
        finally:
            self._suppress_target_notifications = False

    def _invalidate_target_display(self):
        self._invalidate()

    def _on_scrolled(self):
        key = self._state.log
        if key not in self._editors.visible or self._editors.changing:
            return
        stream = self._streams[key]
        before = stream.following
        stream.scrolled(self._editors.remaining(key))
        if before != stream.following:
            self._invalidate()

    def _go(self, page, keyboard=False):
        self._state.page, self._state.scroll = page, 0
        self._state.toast = ""
        self._hover = None
        self._invalidate()
        self._set_focus("page_"+page if keyboard else None)

    def _request_close(self):
        if self._closing or self._state.modal:
            return
        if self._state.running or self._state.busy or self._state.uncertain:
            self._dialog("exit")
        else:
            self._begin_close()

    def _dialog(self, kind, title="", text=""):
        self._return_focus = self._focus
        self._state.modal, self._state.modal_title = kind, title
        self._state.toast = ""
        self._hover = None
        if kind == "detail":
            self._write_text(self._editors.handles["detail"], text)
        self._invalidate()
        self._set_focus("cancel")

    def _dismiss(self):
        self._state.modal = self._state.toast = ""
        self._invalidate()
        self._set_focus(self._return_focus if self._return_focus in self._layout.tabs else None)

    def _details(self, action):
        s = self._state
        if action in ("target", "address"):
            title = "服务地址"
            lines = ["当前访问地址", s.active_url or "尚未连接", "",
                     "下次启动地址", s.validation or s.target_url]
        elif action in ("versions", "summary"):
            title = "运行环境与组件更新"
            lines = [f"{name}    {value or '未检测'}" for name, value in
                     zip(("Node.js", "Git", "Pi", "Pi Web"), s.versions)]
            lines += ["", s.summary or "尚无检查结果", s.update_block]
        else:
            title = "状态详情"
            lines = list(dict.fromkeys(filter(None, (s.status, s.detail, s.error, s.validation, s.summary))))
            if s.error:
                lines += ["", "请在运行日志中核对原因，修正后再试。"]
        self._dialog("detail", title, "\n".join(lines).replace("\r\n", "\n").replace("\n", "\r\n"))

    def _activate(self, action):
        s = self._state
        if self._layout and action in self._layout.disabled:
            self._toast(self._layout.disabled[action])
            return
        if s and s.modal:
            if action == "cancel":
                self._dismiss()
            elif action == "confirm" and s.modal == "exit":
                self._begin_close()
            elif action == "confirm" and s.modal == "update" and not s.update_block:
                self._dismiss()
                self._invoke("on_check_updates")
            elif action == "copy_detail":
                self._copy(self._read_text(self._editors.handles["detail"]))
            return
        if action == "minimize":
            self.minimize()
        elif action == "maximize":
            _api().user32.ShowWindow(self.hwnd, 9 if s.maximized else 3)
        elif action in ("close", "exit"):
            self._request_close()
        elif action.startswith("page_"):
            self._go(action[5:], keyboard=self._focus is not None)
        elif action in ("environment", "components", "history", "configure", "fix"):
            self._go({"history":"logs", "configure":"settings", "fix":"settings"}.get(action, "updates"))
            if action == "fix":
                self._set_focus("host" if s.invalid_host else "port")
        elif action in ("theme", "light", "dark"):
            dark = (not s.dark) if action == "theme" else action == "dark"
            if s.dark != dark and self._call_handler("on_theme_changed", "dark" if dark else "light"):
                s.dark = dark
                self._invalidate()
        elif action in ("details", "target", "address", "versions", "summary"):
            self._details(action)
        elif action == "copy_url":
            self._copy(s.active_url if s.running or s.uncertain else s.target_url)
        elif action in ("host", "port", "stream"):
            self._set_focus(action)
        elif action in ("log_launcher", "log_backend"):
            s.log = action[4:]
            self._invalidate()
        elif action == "copy_log":
            self._copy(self._streams[s.log].text)
        elif action in ("follow", "bottom"):
            stream = self._streams[s.log]
            stream.following = action == "bottom" or not stream.following
            if stream.following:
                stream.unread = 0
                self._editors.bottom(s.log)
            self._invalidate()
        elif action == "update" and not s.update_block:
            self._dialog("update")
        elif action == "custom":
            self._stop_target_save_timer()
            previous = self._use_custom_target
            self._use_custom_target = not previous
            target = self._target_candidate()
            if not target:
                target = self._target_candidate(use_saved_fallback=True)
                self._set_fields(*target[:2])
            if not self._notify_target_changed(*target, force=True):
                self._use_custom_target = previous
            self._animate(action)
            self._invalidate()
        elif action == "auto_update":
            value = not self._auto_update
            if self._call_handler("on_auto_update_changed", value):
                self._auto_update = value
                if s:
                    s.auto_update = value
                self._animate(action)
                self._invalidate_hit(action)
        elif action == "verify":
            # Never encode a query as a start. Neither the saved target nor
            # a half-edited address identifies the operation being checked.
            if (not s.uncertain or not s.can_recheck or s.busy or
                    self._applied_service_revision != self._posted_service_revision):
                return
            self._invoke("on_recheck")
        elif action in ("service", "stop_owned"):
            revision = self._applied_service_revision
            if self._busy or revision != self._posted_service_revision or (s and s.busy):
                return
            if action == "stop_owned":
                if not s.owned_unready:
                    return
                should_run = False
            else:
                if s and (s.uncertain or not s.known):
                    return
                should_run = not self._service_running
            self._stop_target_save_timer()
            if should_run:
                target = self._validated_target()
                if not target or not self._notify_target_changed(*target, force=True):
                    return
            else:
                self._flush_valid_target()
            # Synchronous settings callbacks may themselves drain new events.
            if revision == self._posted_service_revision:
                host = self._target_host if self._use_custom_target else DEFAULT_HOST
                port = self._target_port if self._use_custom_target else DEFAULT_PORT
                self._invoke("on_toggle_service", host, port, should_run)
        elif action == "web" and s.running and not s.busy and not s.uncertain and s.active_url:
            self._invoke("on_open_web")
        elif action == "log":
            self._invoke("on_open_log")

    def _copy(self, value):
        self._toast("已复制" if copy_text(self.hwnd, value) else "复制失败，请重试")

    def _validated_target(self) -> tuple[str, int, bool] | None:
        if not self._use_custom_target:
            # Disabled edit controls may still contain an unfinished value from
            # before the custom-target switch was turned off.  The service will
            # use localhost in this mode, so retain the last valid saved values
            # instead of blocking the action on disabled text.
            return self._target_host, self._target_port, False
        host = self._read_text(self._host_edit).strip()
        port = self._read_text(self._port_edit).strip()
        if not valid_host(host):
            self.set_status("地址无效", "请输入 IP 地址或有效的主机名", "error")
            if self._host_edit:
                _api().user32.SetFocus(self._host_edit)
            return None
        if not _valid_edit_port(port):
            self.set_status("端口无效", "端口范围应为 1–65535", "error")
            if self._port_edit:
                _api().user32.SetFocus(self._port_edit)
            return None
        return host, int(port), True

    def _target_candidate(
        self,
        *,
        use_saved_fallback: bool = False,
    ) -> tuple[str, int, bool] | None:
        host = self._read_text(self._host_edit).strip()
        port = self._read_text(self._port_edit).strip()
        if valid_host(host) and _valid_edit_port(port):
            return host, int(port), self._use_custom_target
        if (
            use_saved_fallback
            and valid_host(self._target_host)
            and valid_port(self._target_port)
        ):
            return (
                self._target_host,
                self._target_port,
                self._use_custom_target,
            )
        return None

    def _schedule_target_save(self) -> None:
        if self._closing or self._suppress_target_notifications or not self.hwnd:
            return
        self._stop_target_save_timer()
        timer = _api().user32.SetTimer(
            self.hwnd,
            TARGET_SAVE_TIMER_ID,
            TARGET_SAVE_DEBOUNCE_MS,
            None,
        )
        self._target_save_timer_active = bool(timer)
        if not timer:
            self._flush_valid_target()

    def _stop_target_save_timer(self) -> None:
        if self._target_save_timer_active and self.hwnd:
            _api().user32.KillTimer(self.hwnd, TARGET_SAVE_TIMER_ID)
        self._target_save_timer_active = False

    def _flush_valid_target(self, *, force: bool = False) -> bool:
        target = self._target_candidate()
        if target is None:
            return False
        return self._notify_target_changed(*target, force=force)

    def _notify_target_changed(
        self,
        host: str,
        port: int,
        custom: bool,
        *,
        force: bool = False,
    ) -> bool:
        target = (host.strip(), int(port), bool(custom))
        if not valid_host(target[0]) or not valid_port(target[1]):
            return False
        if not force and target == self._last_notified_target:
            return True
        if not self._call_handler("on_target_changed", *target):
            return False
        self._target_host, self._target_port, self._use_custom_target = target
        self._last_notified_target = target
        return True

    def _handler(self, name: str) -> Callable[..., Any] | None:
        if self._preview:
            return None
        aliases = {
            "on_check_updates": ("on_check_updates",),
            "on_recheck": ("on_recheck",),
            "on_theme_changed": ("on_theme_changed",),
            "on_toggle_service": ("on_toggle_service", "toggle_service", "toggle"),
            "on_auto_update_changed": (
                "on_auto_update_changed",
                "auto_update_changed",
                "set_auto_update",
            ),
            "on_target_changed": (
                "on_target_changed",
                "target_changed",
                "save_target",
            ),
            "on_open_web": ("on_open_web", "open_web"),
            "on_open_log": ("on_open_log", "open_log", "open_backend"),
            "on_exit": ("on_exit", "exit", "close"),
        }[name]
        for alias in aliases:
            callback = self._callbacks.get(alias)
            if callable(callback):
                return callback
            if isinstance(self._handlers, Mapping):
                callback = self._handlers.get(alias)
            else:
                callback = getattr(self._handlers, alias, None)
            if callable(callback):
                return callback
        return None

    def _invoke(self, name: str, *arguments: Any) -> None:
        if self._preview:
            self._toast("预览模式不会执行此操作")
            return
        revision = self._applied_service_revision
        now = time.monotonic()
        # Start and stop share an in-flight lock. Once complete, debounce only
        # consecutive requests in the same direction, including after retries.
        direction = arguments[2] if name == "on_toggle_service" else None
        previous, sent_at = self._last_dispatch.get(name, (None, -1))
        if name in self._inflight or (direction == previous and now - sent_at < .4):
            return
        self._last_dispatch[name] = direction, now
        self._inflight.add(name)
        self._invalidate()

        def invoke():
            try:
                with self._state_lock:
                    if self._closing or (name in _SERVICE_CALLBACKS and
                                         revision != self._posted_service_revision):
                        return
                # Do not hold the queue lock across a controller callback.
                self._call_handler(name, *arguments)
            finally:
                self._post("done", name)

        threading.Thread(
            target=invoke,
            name=f"piweb-ui-{name.removeprefix('on_')}",
            daemon=True,
        ).start()

    def _call_handler(self, name: str, *arguments: Any) -> bool:
        callback = self._handler(name)
        if callback is None:
            return True
        try:
            callback(*arguments)
            return True
        except Exception as exc:
            self.set_status("操作失败", str(exc), "error")
            return False

    def _begin_close(self) -> None:
        if self._closing:
            return
        self._closing = True
        # The server may become ready and open a browser while saving to a
        # slow disk. Cancel startup as soon as the user confirms the close.
        if not self._exit_called:
            self._exit_called = True
            self._call_handler("on_exit")
        try:
            self._stop_target_save_timer()
            self._flush_valid_target(force=True)
        finally:
            self._destroy_native_window()

    def _destroy_native_window(self) -> None:
        if self.hwnd:
            _api().user32.DestroyWindow(self.hwnd)

    def _read_text(self, control: wintypes.HWND | None) -> str:
        if not control:
            return ""
        api = _api()
        length = api.user32.GetWindowTextLengthW(control)
        buffer = ctypes.create_unicode_buffer(length + 1)
        api.user32.GetWindowTextW(control, buffer, len(buffer))
        return buffer.value

    def _write_text(self, control: wintypes.HWND | None, value: str) -> None:
        if control:
            _api().user32.SetWindowTextW(control, value)

    def _effective_host(self) -> str:
        if not self._use_custom_target:
            return DEFAULT_HOST
        candidate = self._read_text(self._host_edit).strip()
        return candidate if valid_host(candidate) else self._target_host

    def _effective_port(self) -> int:
        if not self._use_custom_target:
            return DEFAULT_PORT
        candidate = self._read_text(self._port_edit).strip()
        return int(candidate) if valid_port(candidate) else self._target_port


# Familiar shorter alias for callers that do not care about the visual theme.
PiWebWindow = ModernPiWebWindow
UiHandlers = WindowHandlers

__all__ = [
    "ModernPiWebWindow",
    "PiWebWindow",
    "UiHandlers",
    "WindowHandlers",
]
