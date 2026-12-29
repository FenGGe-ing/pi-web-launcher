from __future__ import annotations

import io
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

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

    def test_existing_listener_is_reused_and_never_owned(self) -> None:
        popen = mock.Mock()
        manager = BackendManager(self.log, popen=popen)
        with mock.patch(
            "piweb_launcher.backend.is_tcp_ready",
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

    def test_start_uses_shell_false_and_waits_for_tcp(self) -> None:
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
                "piweb_launcher.backend.is_tcp_ready",
                side_effect=[False, True],
            ),
            mock.patch(
                "piweb_launcher.backend._WindowsJob",
                side_effect=OSError("test job unavailable"),
            ),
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
        with mock.patch("piweb_launcher.backend.is_tcp_ready", return_value=False):
            self.assertFalse(manager.start(self.node, self.entry))
        popen.assert_not_called()

    def test_exited_process_is_not_ready_when_another_listener_appears(self) -> None:
        process = FakeProcess()
        process.returncode = 1
        manager = BackendManager(self.log)
        with mock.patch("piweb_launcher.backend.is_tcp_ready", return_value=True):
            self.assertFalse(manager.wait_until_ready(process=process))

    def test_process_exit_during_tcp_probe_is_not_ready(self) -> None:
        process = FakeProcess()

        def connect(*args: object, **kwargs: object) -> bool:
            process.returncode = 17
            return True

        with mock.patch("piweb_launcher.backend.is_tcp_ready", side_effect=connect):
            self.assertFalse(BackendManager(self.log).wait_until_ready(process=process))

    def test_stop_allows_restart(self) -> None:
        manager = BackendManager(self.log)
        with mock.patch("piweb_launcher.backend.is_tcp_ready", return_value=True):
            self.assertTrue(manager.start(self.node, self.entry))
            manager.stop()
            self.assertTrue(manager.start(self.node, self.entry))
        manager.close()

    def test_real_process_stops_restarts_and_closes(self) -> None:
        entry = self.root / "test_server.py"
        entry.write_text(
            "import socket, sys, time\n"
            "listener = socket.socket()\n"
            "listener.bind((sys.argv[2], int(sys.argv[4])))\n"
            "listener.listen()\n"
            "print('ready', flush=True)\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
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
        entry = self.root / "exit_server.py"
        entry.write_text(
            "import os, socket, sys, time\n"
            "listener = socket.socket()\n"
            "listener.bind((sys.argv[2], int(sys.argv[4])))\n"
            "listener.listen()\n"
            "while not os.path.exists('exit.now'): time.sleep(0.01)\n"
            "sys.exit(17)\n",
            encoding="utf-8",
        )
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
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
            mock.patch("piweb_launcher.backend.is_tcp_ready", side_effect=[False, True]),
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
                "piweb_launcher.backend.is_tcp_ready",
                side_effect=[False, True, False, True],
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
                "piweb_launcher.backend.is_tcp_ready",
                side_effect=[False, True, False, True],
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
            mock.patch("piweb_launcher.backend.is_tcp_ready", return_value=False),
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
            with mock.patch("piweb_launcher.backend.is_tcp_ready", return_value=True):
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
