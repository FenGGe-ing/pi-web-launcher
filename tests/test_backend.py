from __future__ import annotations

import io
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from piweb_launcher import backend
from piweb_launcher.backend import (
    BACKEND_CONSOLE_LOG_ENV,
    BackendEvent,
    BackendManager,
    build_backend_command,
    build_backend_console_command,
    build_url,
    rotate_log_files,
    _RotatingLog,
)
from piweb_launcher.models import RuntimeInfo


PIWEB_PAGE = b'<title>Pi Web</title><script src="/_next/static/app.js"></script>'


class FakeProcess:
    def __init__(self, *, pid: int = 4321, output: str = "") -> None:
        self.pid = pid
        self.stdout = io.StringIO(output)
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False
        self.exited = threading.Event()

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if timeout is None:
            self.exited.wait(5)
        if self.returncode is None:
            self.returncode = 0
        self.exited.set()
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


class BackendHelpersTests(unittest.TestCase):
    def test_reopening_log_keeps_one_handle(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = _RotatingLog(Path(directory) / "backend.log", 4096, 1)
            try:
                log.open()
                original = log._stream
                log.write("first\n")
                log.open()
                self.assertIs(log._stream, original)
                log.write("second\n")
            finally:
                log.close()
            self.assertTrue(original.closed)
            self.assertEqual(log.path.read_text(), "first\nsecond\n")

    def test_build_command_is_a_direct_node_invocation(self) -> None:
        command = build_backend_command(
            r"C:\Node\node.exe",
            r"C:\npm\node_modules\@agegr\pi-web\bin\pi-web.js",
            "127.0.0.1",
            30141,
            ("--quiet",),
        )
        self.assertEqual(command[0], r"C:\Node\node.exe")
        self.assertTrue(command[1].endswith("pi-web.js"))
        self.assertEqual(
            command[2:],
            ["--hostname", "127.0.0.1", "--port", "30141", "--quiet"],
        )

    def test_browser_url_maps_bind_all_addresses_to_loopback(self) -> None:
        self.assertEqual(build_url("0.0.0.0", 30141), "http://127.0.0.1:30141")
        self.assertEqual(build_url("::", 30141), "http://[::1]:30141")

    def test_console_command_does_not_contain_a_log_path(self) -> None:
        command = build_backend_console_command(
            r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
        )
        self.assertEqual(
            command[0],
            r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        )
        self.assertIn("-NoExit", command)
        self.assertIn("-LiteralPath", command[-1])
        self.assertIn(BACKEND_CONSOLE_LOG_ENV, command[-1])

    def test_log_rotation_retains_bounded_backups(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "backend.log"
            log.write_text("new", encoding="utf-8")
            log.with_name("backend.log.1").write_text("old", encoding="utf-8")
            rotate_log_files(log, backup_count=2)
            self.assertFalse(log.exists())
            self.assertEqual(
                log.with_name("backend.log.1").read_text(encoding="utf-8"),
                "new",
            )
            self.assertEqual(
                log.with_name("backend.log.2").read_text(encoding="utf-8"),
                "old",
            )


class BackendManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.node = self.root / "node.exe"
        self.entry = self.root / "package" / "bin" / "pi-web.js"
        self.node.write_bytes(b"MZ")
        self.entry.parent.mkdir(parents=True)
        self.entry.write_text("// test", encoding="utf-8")
        self.log = self.root / "logs" / "backend.log"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _serve(self, body: bytes = PIWEB_PAGE, *, host: str = "127.0.0.1") -> int:
        self.reply = (200, {"Content-Type": "text/html; charset=utf-8"}, body)
        self.requests = []

        class Server(ThreadingHTTPServer):
            address_family = socket.AF_INET6 if ":" in host else socket.AF_INET

        class Handler(BaseHTTPRequestHandler):
            def do_GET(handler) -> None:
                self.requests.append((handler.path, handler.headers))
                status, headers, data = self.reply
                handler.send_response(status)
                for header, value in headers.items():
                    handler.send_header(header, value)
                handler.end_headers()
                handler.wfile.write(data)

            def log_message(self, *args: object) -> None:
                pass

        server = Server((host, 0), Handler)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        return server.server_port

    def test_unrelated_listener_is_not_reused_or_opened(self) -> None:
        port = self._serve(b"<title>Other</title>/_next/static/app.js")
        spawn = mock.Mock()
        with (
            mock.patch("piweb_launcher.backend.webbrowser.open") as browser,
            mock.patch("piweb_launcher.backend._terminate_process_tree") as terminate,
            BackendManager(self.log, popen=spawn) as manager,
        ):
            self.assertFalse(manager.start(self.node, self.entry, "127.0.0.1", port))
            self.assertIn(str(port), manager.last_error or "")
            self.assertIn("占用", manager.last_error or "")
            self.assertFalse(manager.existing_service)
            self.assertFalse(manager.is_ready())
            self.assertFalse(manager.snapshot().ready)
            self.assertFalse(manager.open_web())
            spawn.assert_not_called()
            browser.assert_not_called()
        terminate.assert_not_called()
        self.assertTrue(backend.is_tcp_ready("127.0.0.1", port))

    def test_reused_piweb_is_rechecked_and_detached_on_stop(self) -> None:
        port = self._serve()
        with (
            mock.patch("piweb_launcher.backend.webbrowser.open") as browser,
            BackendManager(self.log) as manager,
        ):
            self.assertTrue(manager.start(self.node, self.entry, "0.0.0.0", port))
            self.assertTrue(manager.existing_service)
            self.assertTrue(manager.snapshot().ready)
            self.assertTrue(manager.open_web())
            self.reply = (200, {"Content-Type": "text/html"}, b"unrelated")
            self.assertFalse(manager.is_ready())
            self.assertFalse(manager.open_web())
            manager.stop()
            self.reply = (200, {"Content-Type": "text/html"}, PIWEB_PAGE)
            self.assertFalse(manager.snapshot().ready)
            self.assertFalse(manager.is_ready())
            self.assertFalse(manager.open_web())
            browser.assert_called_once_with(f"http://127.0.0.1:{port}", new=2)
        self.assertTrue(backend.is_piweb_ready("127.0.0.1", port))

    @unittest.skipUnless(socket.has_ipv6, "IPv6 is unavailable")
    def test_probe_ipv6_bind_all_uses_loopback_and_bracketed_host(self) -> None:
        try:
            port = self._serve(host="::1")
        except OSError as exc:
            self.skipTest(f"IPv6 loopback not configured: {exc}")
        self.assertTrue(backend.is_piweb_ready("::", port))
        self.assertEqual(self.requests[0][1]["Host"], f"[::1]:{port}")

    def test_detach_during_probe_does_not_open_a_stale_address(self) -> None:
        manager = BackendManager(self.log)
        with mock.patch.object(backend, "_probe_piweb", return_value=True):
            self.assertTrue(manager.start(self.node, self.entry))

        def detach(*args: object, **kwargs: object) -> bool:
            manager.stop()
            return True

        with (
            mock.patch.object(backend, "_probe_piweb", side_effect=detach),
            mock.patch("piweb_launcher.backend.webbrowser.open") as browser,
            manager,
        ):
            self.assertFalse(manager.open_web())
            browser.assert_not_called()

    def test_close_after_ready_snapshot_prevents_browser_dispatch(self) -> None:
        manager = BackendManager(self.log)
        snapshot = manager.snapshot

        def closing_snapshot():
            target = snapshot()
            self.assertTrue(target.ready)
            manager.close()
            return target

        with (
            mock.patch.object(backend, "_probe_piweb", return_value=True),
            mock.patch.object(manager, "snapshot", side_effect=closing_snapshot),
            mock.patch.object(backend.webbrowser, "open") as browser,
            manager,
        ):
            self.assertTrue(manager.start(self.node, self.entry))
            self.assertFalse(manager.open_web())
            browser.assert_not_called()

    def test_probe_limits_identity_to_root_without_redirects_or_credentials(self) -> None:
        host, port = "127.0.0.1", self._serve()
        for status, headers, body, expected in (
            (302, {"Location": f"http://{host}:{port}/other"}, PIWEB_PAGE, False),
            (401, {"WWW-Authenticate": 'Basic realm="Other"'}, b"", False),
            (401, {"WWW-Authenticate": 'Basic realm="Pi Web", charset="UTF-8"'}, b"", True),
            (200, {"Content-Type": "text/html"}, b"<title>Pi Web</title>", False),
            (200, {"Content-Type": "text/plain"}, PIWEB_PAGE, False),
            (200, {"Content-Type": "text/html"}, b"x" * 65536 + PIWEB_PAGE, False),
            (200, {"Content-Type": "text/html"}, b"<title>PiWeb</title>/_next/", False),
            (200, {"Content-Type": "text/html"}, b"<title>PiWeb</title><link href='/_next/static/style.css'>", True),
        ):
            with self.subTest(status=status, headers=headers, expected=expected):
                self.reply = status, headers, body
                previous = len(self.requests)
                self.assertEqual(backend.is_piweb_ready(host, port), expected)
                self.assertEqual(len(self.requests), previous + 1)
                path, sent = self.requests[-1]
                self.assertEqual(path, "/")
                self.assertNotIn("Cookie", sent)
                self.assertNotIn("Authorization", sent)

    def test_lookalike_html_cannot_be_reused_or_opened(self) -> None:
        host, port = "127.0.0.1", self._serve()
        for page in (
            b"<title>Pi Web</title>Pi Coding Agent",
            b'<title>Pi Web</title><meta name="description" content="Pi Web interface for the pi coding agent"/>',
            b"<title>Pi Web</title>Example: /_next/static/app.js",
        ):
            self.reply = 200, {"Content-Type": "text/html"}, page
            spawn = mock.Mock()
            with (
                self.subTest(page=page),
                mock.patch.object(backend.webbrowser, "open") as browser,
                BackendManager(self.log, popen=spawn) as manager,
            ):
                self.assertFalse(backend.is_piweb_ready(host, port))
                self.assertFalse(manager.start(self.node, self.entry, host, port))
                self.assertIn("占用", manager.last_error or "")
                self.assertFalse(manager.existing_service)
                self.assertFalse(manager.open_web())
                browser.assert_not_called()
                spawn.assert_not_called()

    def test_password_entry_requires_distinct_piweb_challenge(self) -> None:
        host, port = "127.0.0.1", self._serve()
        # Pi Web 0.8.11 returns plain text, without an HTML title or assets.
        for challenge, expected in (
            ('Basic realm="Pi Web", charset="UTF-8"', True),
            ('Basic realm="Pi Web"', False),
            ('Basic realm="PiWeb", charset="UTF-8"', False),
            ('Basic realm="pi web", charset="UTF-8"', False),
            ('Basic realm="Pi  Web", charset="UTF-8"', False),
            ('Basic realm="Pi Web", charset="ascii"', False),
            ('Basic realm="Pi Web", charset="UTF-8", realm="Other"', False),
        ):
            with self.subTest(challenge=challenge):
                self.reply = (
                    401,
                    {"WWW-Authenticate": challenge, "Content-Type": "text/plain;charset=UTF-8"},
                    b"Authentication required",
                )
                self.assertEqual(backend.is_piweb_ready(host, port), expected)
                self.assertNotIn("Authorization", self.requests[-1][1])

    def test_silent_listener_is_occupied_and_probe_is_bounded(self) -> None:
        spawn = mock.Mock()
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            with BackendManager(self.log, popen=spawn, connect_timeout=0.05) as manager:
                started = time.monotonic()
                self.assertFalse(manager.start(self.node, self.entry, "127.0.0.1", port))
                self.assertLess(time.monotonic() - started, 1)
                self.assertIn("占用", manager.last_error or "")
                spawn.assert_not_called()

    def test_existing_listener_is_reused_and_never_owned(self) -> None:
        popen = mock.Mock()
        manager = BackendManager(self.log, popen=popen)
        with mock.patch(
            "piweb_launcher.backend._probe_piweb",
            return_value=True,
        ):
            result = manager.start(
                RuntimeInfo(node_exe=self.node),
                self.entry,
                "localhost",
                30141,
            )
        self.assertTrue(result)
        self.assertTrue(manager.existing_service)
        self.assertIsNone(manager.process)
        popen.assert_not_called()
        manager.stop()
        self.assertFalse(manager.existing_service)

    def test_start_uses_shell_false_and_waits_for_piweb(self) -> None:
        process = FakeProcess(output="ready\n")
        popen = mock.Mock(return_value=process)
        output: list[str] = []
        manager = BackendManager(
            self.log,
            popen=popen,
            on_output=output.append,
            readiness_timeout=0.5,
            poll_interval=0.01,
        )
        with (
            mock.patch(
                "piweb_launcher.backend._probe_piweb",
                side_effect=[None, False, True],
            ),
            mock.patch(
                "piweb_launcher.backend._WindowsJob",
                side_effect=OSError("test job unavailable"),
            ),
            mock.patch("piweb_launcher.backend._terminate_process_tree"),
        ):
            self.assertTrue(
                manager.start(
                    RuntimeInfo(node_exe=self.node),
                    self.entry,
                    "localhost",
                    30141,
                    {"TEST_VALUE": "1"},
                )
            )
        command = popen.call_args.args[0]
        options = popen.call_args.kwargs
        self.assertEqual(command[0], str(self.node))
        self.assertEqual(command[1], str(self.entry))
        self.assertFalse(options["shell"])
        self.assertEqual(options["stdin"], subprocess.DEVNULL)
        self.assertEqual(options["stderr"], subprocess.STDOUT)
        self.assertEqual(options["env"]["HOST"], "localhost")
        self.assertEqual(options["env"]["PORT"], "30141")
        manager._reader_thread.join(timeout=1.0)  # type: ignore[union-attr]
        self.assertEqual(output, ["ready"])
        # A fake PID must never reach the system's process-tree terminator.
        with mock.patch("piweb_launcher.backend._terminate_process_tree"):
            manager.stop()

    def test_invalid_or_missing_runtime_does_not_spawn(self) -> None:
        popen = mock.Mock()
        manager = BackendManager(self.log, popen=popen)
        self.assertFalse(
            manager.start(
                RuntimeInfo(node_exe=self.root / "missing-node.exe"),
                self.entry,
            )
        )
        self.assertIn("Node.js", manager.last_error or "")
        popen.assert_not_called()

    def test_close_prevents_later_start(self) -> None:
        popen = mock.Mock(side_effect=OSError("should not spawn"))
        manager = BackendManager(self.log, popen=popen)
        manager.close()
        with mock.patch("piweb_launcher.backend._probe_piweb", return_value=None):
            self.assertFalse(manager.start(self.node, self.entry))
        popen.assert_not_called()

    def test_exited_process_is_not_ready_when_another_listener_appears(self) -> None:
        process = FakeProcess()
        process.returncode = 1
        manager = BackendManager(self.log)
        with mock.patch("piweb_launcher.backend._probe_piweb", return_value=True):
            self.assertFalse(manager.wait_until_ready(process=process))

    def test_process_exit_during_piweb_probe_is_not_ready(self) -> None:
        process = FakeProcess()

        def connect(*args: object, **kwargs: object) -> bool:
            process.returncode = 17
            return True

        with mock.patch("piweb_launcher.backend._probe_piweb", side_effect=connect):
            self.assertFalse(BackendManager(self.log).wait_until_ready(process=process))

    def test_stop_allows_restart(self) -> None:
        manager = BackendManager(self.log)
        with mock.patch("piweb_launcher.backend._probe_piweb", return_value=True):
            self.assertTrue(manager.start(self.node, self.entry))
            manager.stop()
            self.assertTrue(manager.start(self.node, self.entry))
        manager.close()

    def _server_process_target(self) -> tuple[Path, int]:
        entry = self.root / "test_server.py"
        entry.write_text(
            "import os, sys\n"
            "from http.server import HTTPServer, BaseHTTPRequestHandler\n"
            "class Handler(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        self.send_response(200)\n"
            "        self.send_header('Content-Type', 'text/html')\n"
            "        self.end_headers()\n"
            f"        self.wfile.write({PIWEB_PAGE!r})\n"
            "with HTTPServer((sys.argv[2], int(sys.argv[4])), Handler) as server:\n"
            "    server.timeout = 0.02\n"
            "    while not os.path.exists('exit.now'): server.handle_request()\n"
            "sys.exit(17)\n",
            encoding="utf-8",
        )
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            return entry, reservation.getsockname()[1]

    def test_real_process_stops_restarts_and_closes(self) -> None:
        entry, port = self._server_process_target()
        manager = BackendManager(self.log, readiness_timeout=5)
        try:
            self.assertTrue(manager.start(sys.executable, entry, "127.0.0.1", port))
            process = manager.process
            self.assertIsNotNone(process)
            self.assertFalse(manager.existing_service)
            manager.stop()
            self.assertIsNotNone(process.poll())

            self.assertTrue(manager.start(sys.executable, entry, "127.0.0.1", port))
            restarted = manager.process
            self.assertIsNotNone(restarted)
            manager.close()
            self.assertIsNotNone(restarted.poll())
            self.assertFalse(manager.start(sys.executable, entry, "127.0.0.1", port))
        finally:
            manager.close()

    def test_real_exit_after_ready_reports_failure_and_releases_resources(self) -> None:
        entry, port = self._server_process_target()
        failed = threading.Event()
        events: list[str] = []

        def on_event(event: BackendEvent) -> None:
            events.append(event.kind)
            if event.kind == "failed":
                failed.set()

        with BackendManager(self.log, readiness_timeout=5, on_event=on_event) as manager:
            self.assertTrue(manager.start(sys.executable, entry, "127.0.0.1", port))
            self.assertIsNotNone(manager.process)
            stream = manager._log._stream
            reader = manager._reader_thread
            (self.root / "exit.now").touch()
            self.assertTrue(failed.wait(3), events)
            self.assertIn("17", manager.last_error or "")
            self.assertIsNone(manager.process)
            self.assertIsNone(manager._job)
            self.assertIsNone(manager._reader_thread)
            self.assertTrue(stream.closed)
            self.assertFalse(reader.is_alive())
            manager.stop()
            manager.stop()
            self.assertNotIn("stopped", events)

            (self.root / "exit.now").unlink()
            self.assertTrue(manager.start(sys.executable, entry, "127.0.0.1", port))
            self.assertIsNotNone(manager.process)
            self.assertIsNone(manager.last_error)
        self.assertEqual(events.count("failed"), 1)
        self.assertEqual(events.count("stopped"), 1)

    def test_callbacks_are_bound_to_the_process_at_start(self) -> None:
        process = FakeProcess(output="original output\n")
        events: list[str] = []
        output: list[str] = []
        other = mock.Mock()
        failed = threading.Event()

        def on_event(event: BackendEvent) -> None:
            events.append(event.kind)
            if event.kind == "failed":
                failed.set()

        def spawn(*args: object, **kwargs: object) -> FakeProcess:
            manager.on_event = other
            manager.on_output = other
            return process

        manager = BackendManager(
            self.log, popen=spawn, on_event=on_event, on_output=output.append
        )
        with (
            mock.patch("piweb_launcher.backend._probe_piweb", side_effect=[None, True]),
            mock.patch("piweb_launcher.backend._WindowsJob") as job,
            mock.patch("piweb_launcher.backend._terminate_process_tree"),
            manager,
        ):
            self.assertTrue(manager.start(self.node, self.entry))
            manager._reader_thread.join(1)
            # A failure writing the final log line must not swallow the event.
            with mock.patch.object(manager._log, "write", side_effect=OSError):
                process.returncode = 17
                process.exited.set()
                self.assertTrue(failed.wait(1))
            self.assertEqual(events, ["starting", "ready", "failed"])
            self.assertEqual(output, ["original output"])
            other.assert_not_called()
            if sys.platform == "win32":
                job.return_value.close.assert_called_once()

    def test_late_output_from_stopped_process_does_not_enter_new_log(self) -> None:
        old, new = FakeProcess(), FakeProcess(output="new line\n")
        reading, release = threading.Event(), threading.Event()

        class DelayedPipe(io.StringIO):
            def readline(self, *args: object) -> str:
                reading.set()
                release.wait(5)
                return super().readline()

        old.stdout = DelayedPipe("old line\n")
        output: list[str] = []
        manager = BackendManager(self.log, popen=mock.Mock(side_effect=[old, new]))
        with (
            mock.patch(
                "piweb_launcher.backend._probe_piweb",
                side_effect=[None, True, None, True],
            ),
            mock.patch("piweb_launcher.backend._WindowsJob"),
            mock.patch("piweb_launcher.backend._terminate_process_tree"),
            manager,
        ):
            try:
                self.assertTrue(manager.start(self.node, self.entry))
                reader = manager._reader_thread
                self.assertTrue(reading.wait(1))
                with mock.patch.object(reader, "join"):  # Simulate a join timeout.
                    manager.stop()
                manager.on_output = output.append
                self.assertTrue(manager.start(self.node, self.entry))
            finally:
                release.set()
            reader.join(1)
            manager._reader_thread.join(1)
            self.assertEqual(output, ["new line"])
            self.assertNotIn("old line", self.log.read_text(encoding="utf-8"))

    def test_old_exit_after_restart_cannot_claim_new_process(self) -> None:
        old, new = FakeProcess(), FakeProcess()  # Even a recycled PID is distinct.
        waiting, release = threading.Event(), threading.Event()
        observers: list[threading.Thread] = []
        events: list[str] = []
        original_wait = old.wait

        def delayed_wait(timeout: float | None = None) -> int:
            if timeout is None:
                observers.append(threading.current_thread())
                waiting.set()
                release.wait(5)
            return original_wait(timeout)

        old.wait = delayed_wait
        manager = BackendManager(
            self.log,
            popen=mock.Mock(side_effect=[old, new]),
            on_event=lambda event: events.append(event.kind),
        )
        with (
            mock.patch(
                "piweb_launcher.backend._probe_piweb",
                side_effect=[None, True, None, True],
            ),
            mock.patch("piweb_launcher.backend._WindowsJob"),
            mock.patch("piweb_launcher.backend._terminate_process_tree"),
            manager,
        ):
            try:
                self.assertTrue(manager.start(self.node, self.entry))
                self.assertTrue(waiting.wait(1))
                manager.stop()
                self.assertTrue(manager.start(self.node, self.entry))
            finally:
                release.set()
            observers[0].join(1)
            self.assertFalse(observers[0].is_alive())
            self.assertIs(manager.process, new)
            self.assertIsNone(manager.last_error)
            self.assertFalse(manager._log._stream.closed)
        self.assertEqual(events.count("stopped"), 2)
        self.assertNotIn("failed", events)

    def test_close_during_spawn_cleans_up_the_late_process(self) -> None:
        process = FakeProcess()
        spawned = threading.Event()
        resume = threading.Event()
        results: list[bool] = []
        errors: list[Exception] = []

        def popen(*args: object, **kwargs: object) -> FakeProcess:
            spawned.set()
            if not resume.wait(2):
                raise RuntimeError("test did not resume spawn")
            return process

        manager = BackendManager(self.log, popen=popen, readiness_timeout=0.05)

        def start() -> None:
            try:
                results.append(manager.start(self.node, self.entry))
            except Exception as exc:
                errors.append(exc)

        with (
            mock.patch("piweb_launcher.backend._probe_piweb", return_value=None),
            mock.patch("piweb_launcher.backend._WindowsJob", side_effect=OSError),
            mock.patch("piweb_launcher.backend._terminate_process_tree") as cleanup,
        ):
            worker = threading.Thread(target=start)
            worker.start()
            closer = threading.Thread(target=manager.close)
            try:
                self.assertTrue(spawned.wait(1))
                closer.start()
                self.assertTrue(manager._closed.wait(1))
            finally:
                resume.set()
                worker.join(3)
                if closer.ident is not None:
                    closer.join(3)
            self.assertFalse(worker.is_alive())
            self.assertFalse(closer.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(results, [False])
            self.assertIsNone(manager.process)
            cleanup.assert_called_once_with(process, 5.0)

    def test_stop_of_owned_process_uses_tree_cleanup_fallback(self) -> None:
        process = FakeProcess()
        manager = BackendManager(self.log)
        manager._process = process  # lifecycle setup without starting Node
        manager._log.open()
        with mock.patch(
            "piweb_launcher.backend._terminate_process_tree"
        ) as terminate_tree:
            manager.stop()
        terminate_tree.assert_called_once_with(process, 5.0)
        self.assertIsNone(manager.process)

    def test_failed_stop_keeps_owned_process_and_log_for_retry(self) -> None:
        process = FakeProcess()
        events: list[str] = []
        manager = BackendManager(self.log)
        manager._process = process
        manager._process_on_event = lambda event: events.append(event.kind)
        manager._log.open()
        with (
            mock.patch.object(backend, "_terminate_process_tree") as tree,
            mock.patch.object(backend, "_probe_piweb", return_value=False) as probe,
            manager,
        ):
            stream = manager._log._stream
            with (
                mock.patch.object(
                    process, "wait", side_effect=subprocess.TimeoutExpired("node", 0.1)
                ),
                mock.patch.object(process, "kill", side_effect=PermissionError),
            ):
                with self.assertRaisesRegex(RuntimeError, "退出"):
                    manager.stop(timeout=0.1)
                self.assertIs(manager.process, process)
                self.assertFalse(stream.closed)
                snapshot = manager.snapshot()
                self.assertTrue(snapshot.running)
                self.assertFalse(snapshot.ready)
                self.assertEqual(snapshot.pid, process.pid)
                self.assertIn("退出", snapshot.last_error or "")
                probe.return_value = True
                with self.assertRaisesRegex(RuntimeError, "退出"):
                    manager.start(self.node, self.entry)
                self.assertIs(manager.process, process)
                self.assertNotIn("stopped", events)
                self.assertNotIn("failed", events)
            manager.stop()
            self.assertEqual(
                tree.call_args_list, [mock.call(process, 0.1)] + [mock.call(process, 5.0)] * 2
            )
            self.assertIsNone(manager.process)
            self.assertIsNone(manager.last_error)
            self.assertTrue(stream.closed)
            self.assertEqual(events.count("stopped"), 1)

    def test_stop_confirms_asynchronous_kill_before_reporting_stopped(self) -> None:
        process = FakeProcess()
        manager = BackendManager(self.log)
        manager._process = process
        observations = []
        manager._process_on_event = lambda event: observations.append(
            (event.kind, process.poll())
        )
        waits = []

        def wait(timeout: float) -> int:
            waits.append(timeout)
            if len(waits) == 1:
                raise subprocess.TimeoutExpired("node", timeout)
            process.returncode = 17
            return 17

        with (
            mock.patch.object(backend, "_terminate_process_tree"),
            mock.patch.object(process, "wait", side_effect=wait),
            mock.patch.object(process, "kill") as kill,
        ):
            manager.stop(timeout=0.1)
        kill.assert_called_once_with()
        self.assertEqual(observations, [("stopped", 17)])
        self.assertIsNone(manager.process)

    def test_late_exit_after_failed_close_releases_log_without_second_kill(self) -> None:
        process = FakeProcess()
        stopped = threading.Event()
        events: list[str] = []

        def on_event(event: BackendEvent) -> None:
            events.append(event.kind)
            if event.kind == "stopped":
                stopped.set()

        original_wait = process.wait

        def wait(timeout: float | None = None) -> int:
            if timeout is not None and process.poll() is None:
                raise subprocess.TimeoutExpired("node", timeout)
            return original_wait(timeout)

        manager = BackendManager(
            self.log, popen=mock.Mock(return_value=process), on_event=on_event
        )
        with (
            mock.patch.object(backend, "_WindowsJob", side_effect=OSError),
            mock.patch.object(backend, "_terminate_process_tree") as tree,
            mock.patch.object(backend, "_probe_piweb", side_effect=[None, True]),
            mock.patch.object(process, "wait", side_effect=wait),
            mock.patch.object(process, "kill", side_effect=PermissionError),
            manager,
        ):
            self.assertTrue(manager.start(self.node, self.entry))
            stream = manager._log._stream
            try:
                with self.assertRaises(RuntimeError):
                    manager.close()
                self.assertIs(manager.process, process)
                self.assertFalse(stream.closed)
                self.assertFalse(stopped.is_set())
            finally:
                process.returncode = 17
                process.exited.set()
            self.assertTrue(stopped.wait(1))
            self.assertIsNone(manager.process)
            self.assertTrue(stream.closed)
            self.assertNotIn("failed", events)
        tree.assert_called_once_with(process, 5.0)
        self.assertEqual(events.count("stopped"), 1)

    def test_restart_after_exit_releases_old_job_and_log(self) -> None:
        manager = BackendManager(self.log)
        old = FakeProcess()
        old.returncode = 1
        manager._process = old
        job = mock.Mock()
        manager._job = job
        manager._log.open()
        old_stream = manager._log._stream
        try:
            with mock.patch("piweb_launcher.backend._probe_piweb", return_value=True):
                self.assertTrue(manager.start(self.node, self.entry))
            self.assertTrue(old_stream.closed)
            job.close.assert_called_once()
            self.assertIsNone(manager._job)
        finally:
            manager.close()

    def test_console_is_reused_across_stop_and_closed_on_exit(self) -> None:
        console = FakeProcess(pid=9876)
        manager = BackendManager(self.log)
        with (
            mock.patch.object(manager, "_open_backend_console", return_value=console) as spawn,
            mock.patch("piweb_launcher.backend._terminate_process_tree") as terminate,
        ):
            self.assertIs(manager.open_backend_console(), console)
            manager.stop()
            self.assertIs(manager.open_backend_console(), console)
            spawn.assert_called_once()
            terminate.assert_not_called()
            manager.close()
            terminate.assert_called_once_with(console, 5.0)
            manager.close()
            terminate.assert_called_once()
            with self.assertRaises(OSError):
                manager.open_backend_console()

    def test_closed_console_can_be_reopened(self) -> None:
        old = FakeProcess(pid=9876)
        old.returncode = 0
        new = FakeProcess(pid=9877)
        manager = BackendManager(self.log)
        with (
            mock.patch.object(manager, "_open_backend_console", side_effect=[old, new]) as spawn,
            mock.patch("piweb_launcher.backend._terminate_process_tree"),
        ):
            self.assertIs(manager.open_backend_console(), old)
            self.assertIs(manager.open_backend_console(), new)
            self.assertEqual(spawn.call_count, 2)
            manager.close()

    @unittest.skipUnless(sys.platform == "win32", "Windows-only behavior")
    def test_console_rejection_falls_back_to_owned_handle_before_wait(self) -> None:
        console = FakeProcess(pid=9876)
        manager = BackendManager(self.log)
        with (
            mock.patch.object(manager, "_open_backend_console", return_value=console),
            mock.patch("piweb_launcher.backend.subprocess.run") as taskkill,
            mock.patch.object(console, "terminate", wraps=console.terminate) as terminate,
            mock.patch.object(console, "wait", wraps=console.wait) as wait,
        ):
            taskkill.return_value.returncode = 1
            lifecycle = mock.Mock()
            lifecycle.attach_mock(terminate, "terminate")
            lifecycle.attach_mock(wait, "wait")
            manager.open_backend_console()
            manager.close()
            manager.close()
            taskkill.assert_called_once()
            self.assertEqual(taskkill.call_args.args[0][1:], ["/PID", "9876", "/T", "/F"])
            self.assertEqual(lifecycle.mock_calls[0], mock.call.terminate())
            self.assertIsNotNone(console.poll())

    @unittest.skipUnless(__import__("os").name == "nt", "Windows-only behavior")
    def test_open_console_uses_literal_env_path_and_a_new_console(self) -> None:
        log = self.root / "logs $(Write-Error injected); &" / "backend log.log"
        console_process = FakeProcess(pid=9876)
        console_popen = mock.Mock(return_value=console_process)
        manager = BackendManager(log, console_popen=console_popen)
        powershell = Path(
            r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
        )
        with mock.patch(
            "piweb_launcher.backend._windows_powershell_executable",
            return_value=powershell,
        ):
            result = manager.open_backend_console()

        self.assertIs(result, console_process)
        command = console_popen.call_args.args[0]
        options = console_popen.call_args.kwargs
        self.assertEqual(command[0], str(powershell))
        self.assertNotIn(str(log.resolve()), command)
        self.assertEqual(
            options["env"][BACKEND_CONSOLE_LOG_ENV],
            str(log.resolve()),
        )
        self.assertFalse(options["shell"])
        self.assertTrue(
            options["creationflags"]
            & getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
        )
        self.assertTrue(log.is_file())


if __name__ == "__main__":
    unittest.main()
