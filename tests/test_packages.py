from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from http.client import BadStatusLine, IncompleteRead
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from piweb_launcher.models import (
    PackageSpec,
    PackageState,
    RegistryCacheEntry,
    RegistryResult,
    UpdateAction,
)
from piweb_launcher.packages import (
    REGISTRY_BASE_URL,
    REGISTRY_MIRROR_BASE_URL,
    PackageManager,
    RegistryClient,
    decide_update,
    inspect_global_package,
    package_directory,
    resolve_npm_prefix,
)


TEST_SPEC = PackageSpec("@scope/tool", ("tool",), ("build",))


def _write_package(
    prefix: Path,
    spec: PackageSpec = TEST_SPEC,
    *,
    version: str = "1.2.3",
    entry: str = "bin/tool.js",
    include_entry: bool = True,
    include_required: bool = True,
) -> Path:
    package_dir = package_directory(prefix, spec.name)
    package_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "name": spec.name,
        "version": version,
        "bin": {spec.bin_names[0]: entry},
    }
    (package_dir / "package.json").write_text(
        json.dumps(manifest),
        encoding="utf-8",
    )
    if include_entry:
        entry_path = package_dir / Path(entry)
        entry_path.parent.mkdir(parents=True, exist_ok=True)
        entry_path.write_text("console.log('ok')", encoding="utf-8")
    if include_required:
        for relative in spec.required_paths:
            (package_dir / relative).mkdir(parents=True, exist_ok=True)
    return package_dir


def test_inspect_global_package_reads_manifest_entry_and_build(tmp_path: Path) -> None:
    _write_package(tmp_path)
    state = inspect_global_package(tmp_path, TEST_SPEC)
    assert state.complete
    assert state.version == "1.2.3"
    assert state.entry_path == (
        package_directory(tmp_path, TEST_SPEC.name) / "bin" / "tool.js"
    ).resolve()


def test_inspect_rejects_missing_artifact(tmp_path: Path) -> None:
    _write_package(tmp_path, include_required=False)
    state = inspect_global_package(tmp_path, TEST_SPEC)
    assert not state.complete
    assert state.reason == "required path is missing: build"


def test_inspect_rejects_bin_path_traversal(tmp_path: Path) -> None:
    package_dir = _write_package(tmp_path, entry="../outside.js", include_entry=False)
    (package_dir.parent / "outside.js").write_text("bad", encoding="utf-8")
    state = inspect_global_package(tmp_path, TEST_SPEC)
    assert not state.complete
    assert "escapes" in (state.reason or "")


def test_prefix_resolution_finds_existing_appdata_install(tmp_path: Path) -> None:
    runtime_prefix = tmp_path / "managed-node"
    runtime_prefix.mkdir()
    appdata = tmp_path / "Roaming"
    existing_prefix = appdata / "npm"
    _write_package(existing_prefix)

    selected = resolve_npm_prefix(
        runtime_prefix=runtime_prefix,
        environ={"APPDATA": str(appdata)},
        specs=(TEST_SPEC,),
    )
    assert selected == existing_prefix


def test_decisions_cover_update_keep_ahead_offline_and_missing() -> None:
    local = PackageState("pkg", True, version="1.2.3")
    assert decide_update(local, "1.2.3").action is UpdateAction.KEEP
    assert decide_update(local, "2.0.0").action is UpdateAction.UPDATE
    assert decide_update(local, "1.0.0").action is UpdateAction.AHEAD
    assert decide_update(local, None).action is UpdateAction.OFFLINE

    missing = PackageState("pkg", False, reason="missing")
    assert decide_update(missing, "2.0.0").action is UpdateAction.INSTALL
    blocked = decide_update(missing, RegistryResult("pkg", error="offline"))
    assert blocked.action is UpdateAction.BLOCKED
    assert not blocked.can_launch


class _Response:
    def __init__(
        self,
        body: bytes = b"",
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        url: str = "https://registry.npmjs.org/%40scope%2Ftool/latest",
    ) -> None:
        self.body = body
        self.offset = 0
        self.status = status
        self.headers = headers or {}
        self.url = url

    def read(self, amount: int) -> bytes:
        chunk = self.body[self.offset : self.offset + amount]
        self.offset += len(chunk)
        return chunk

    def geturl(self) -> str:
        return self.url

    def close(self) -> None:
        pass


class _Opener:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = responses
        self.requests: list[tuple[Any, float]] = []

    def open(self, request: Any, *, timeout: float) -> _Response:
        self.requests.append((request, timeout))
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def test_registry_uses_encoded_latest_url_and_etag() -> None:
    opener = _Opener(
        [
            _Response(
                b'{"name":"@scope/tool","version":"2.0.0"}',
                headers={"ETag": '"new"'},
            )
        ]
    )
    client = RegistryClient(opener=opener)
    result = client.fetch_latest(
        "@scope/tool",
        RegistryCacheEntry("1.2.3", etag='"old"'),
    )

    assert result.version == "2.0.0"
    assert result.etag == '"new"'
    request, timeout = opener.requests[0]
    assert request.full_url.endswith("/%40scope%2Ftool/latest")
    assert request.get_header("If-none-match") == '"old"'
    assert 0 < timeout <= 1.5


def test_registry_falls_back_from_official_to_npmmirror() -> None:
    opener = _Opener(
        [
            urllib.error.URLError("official unavailable"),
            _Response(
                b'{"name":"@scope/tool","version":"2.1.0"}',
                headers={"ETag": '"mirror"'},
                url=(
                    "https://registry.npmmirror.com/"
                    "%40scope%2Ftool/latest"
                ),
            ),
        ]
    )
    client = RegistryClient(opener=opener)
    result = client.fetch_latest(
        "@scope/tool",
        RegistryCacheEntry("1.2.3", etag='"old"'),
    )

    assert result.version == "2.1.0"
    assert result.etag == '"mirror"'
    assert len(opener.requests) == 2
    assert opener.requests[0][0].full_url.startswith(REGISTRY_BASE_URL)
    assert opener.requests[1][0].full_url.startswith(REGISTRY_MIRROR_BASE_URL)
    assert opener.requests[1][0].get_header("If-none-match") == '"old"'
    assert 0 < opener.requests[0][1] <= 1.5
    assert 0 < opener.requests[1][1] <= 3.0


def test_registry_rejected_redirect_falls_back_to_mirror() -> None:
    opener = _Opener([
        ValueError("registry URL is not a trusted HTTPS endpoint"),
        _Response(
            b'{"name":"@scope/tool","version":"2.1.0"}',
            url=f"{REGISTRY_MIRROR_BASE_URL}/%40scope%2Ftool/latest",
        ),
    ])
    result = RegistryClient(opener=opener).fetch_latest(TEST_SPEC.name)
    assert result.version == "2.1.0"
    assert len(opener.requests) == 2


def test_registry_broken_http_falls_back_to_mirror() -> None:
    class TruncatedResponse(_Response):
        def read1(self, amount: int) -> bytes:
            raise IncompleteRead(b"{")

    for failure in (BadStatusLine("broken"), TruncatedResponse()):
        opener = _Opener([
            failure,
            _Response(
                b'{"version":"2.1.0"}',
                url=f"{REGISTRY_MIRROR_BASE_URL}/%40scope%2Ftool/latest",
            ),
        ])
        result = RegistryClient(opener=opener).fetch_latest(TEST_SPEC.name)
        assert result.version == "2.1.0"
        assert len(opener.requests) == 2
        assert opener.requests[1][0].full_url.startswith(REGISTRY_MIRROR_BASE_URL)


def test_registry_304_reuses_cached_version() -> None:
    opener = _Opener([_Response(status=304)])
    client = RegistryClient(opener=opener)
    result = client.fetch_latest(
        "@scope/tool",
        RegistryCacheEntry("1.2.3", etag='"old"'),
    )
    assert result.version == "1.2.3"
    assert result.not_modified


def test_registry_rejects_untrusted_final_redirect() -> None:
    opener = _Opener(
        [
            _Response(
                b'{"version":"9.9.9"}',
                url="https://evil.example/latest",
            )
        ]
    )
    result = RegistryClient(
        base_url=REGISTRY_BASE_URL,
        opener=opener,
    ).fetch_latest("@scope/tool")
    assert result.version is None
    assert "trusted HTTPS" in (result.error or "")


def test_registry_rejects_oversized_response() -> None:
    opener = _Opener(
        [_Response(b"x" * 20, headers={"Content-Length": "20"})]
    )
    result = RegistryClient(
        base_url=REGISTRY_BASE_URL,
        opener=opener,
        max_bytes=10,
    ).fetch_latest("@scope/tool")
    assert result.version is None
    assert "size limit" in (result.error or "")


def test_registry_body_read_obeys_monotonic_deadline() -> None:
    class _Clock:
        value = 0.0

        def __call__(self) -> float:
            return self.value

    class _SlowResponse(_Response):
        def __init__(self, clock: _Clock) -> None:
            super().__init__(b'{"name":"@scope/tool","version":"2.0.0"}')
            self.clock = clock

        def read1(self, amount: int) -> bytes:
            self.clock.value += 0.6
            return _Response.read(self, min(amount, 1))

        def read(self, amount: int) -> bytes:
            del amount
            raise AssertionError("read1() should be preferred for HTTP responses")

    clock = _Clock()
    result = RegistryClient(
        base_url=REGISTRY_BASE_URL,
        opener=_Opener([_SlowResponse(clock)]),
        timeout=1.0,
        monotonic=clock,
    ).fetch_latest("@scope/tool")

    assert result.version is None
    assert "timed out" in (result.error or "")


def test_fetch_many_returns_on_budget_without_executor_workers() -> None:
    import concurrent.futures.thread as futures_thread

    release = threading.Event()

    class _BlockingClient(RegistryClient):
        def fetch_latest(
            self,
            package_name: str,
            cache: RegistryCacheEntry | None = None,
            *,
            timeout: float | None = None,
        ) -> RegistryResult:
            del cache, timeout
            release.wait(5)
            return RegistryResult(package_name, version="9.9.9")

    client = _BlockingClient()
    executor_threads_before = set(futures_thread._threads_queues)
    started = time.monotonic()
    results = client.fetch_many(("@scope/one", "@scope/two"), timeout=0.05)
    elapsed = time.monotonic() - started

    assert elapsed < 0.5
    assert all(result.error == "registry check timed out" for result in results.values())
    assert set(futures_thread._threads_queues) == executor_threads_before

    release.set()
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline and any(
        thread.name.startswith("piweb-registry-worker-")
        for thread in threading.enumerate()
    ):
        time.sleep(0.01)
    assert not any(
        thread.name.startswith("piweb-registry-worker-")
        for thread in threading.enumerate()
    )
    assert all(result.error == "registry check timed out" for result in results.values())


def test_registry_rejects_untrusted_configured_source() -> None:
    try:
        RegistryClient(base_url="https://evil.example")
    except ValueError as exc:
        assert "trusted HTTPS" in str(exc)
    else:
        raise AssertionError("untrusted registry URL was accepted")


def test_install_uses_exact_version_and_revalidates(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def runner(command: list[str], **kwargs: Any) -> Any:
        calls.append((command, kwargs))
        _write_package(prefix, version="2.0.0")
        return SimpleNamespace(returncode=0, stdout="installed", stderr="")

    manager = PackageManager(
        tmp_path / "npm.exe",
        npm_prefix=prefix,
        specs=(TEST_SPEC,),
        runner=runner,
        environ={"APPDATA": str(tmp_path / "unused")},
    )
    missing = PackageState(TEST_SPEC.name, False, reason="missing")
    result = manager.install_exact(decide_update(missing, "2.0.0"))

    assert result.success
    command, kwargs = calls[0]
    assert command[-1] == "@scope/tool@2.0.0"
    assert "--global" in command
    assert command[command.index("--prefix") + 1] == str(prefix)
    assert "list" not in command
    assert command[command.index("--registry") + 1] == REGISTRY_BASE_URL
    assert kwargs["shell"] is False
    assert len(calls) == 1


def test_install_retries_exact_version_with_npmmirror(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def runner(command: list[str], **kwargs: Any) -> Any:
        calls.append((command, kwargs))
        if len(calls) == 1:
            return SimpleNamespace(
                returncode=1,
                stdout="",
                stderr="official unavailable",
            )
        _write_package(prefix, version="2.0.0")
        return SimpleNamespace(returncode=0, stdout="installed", stderr="")

    manager = PackageManager(
        tmp_path / "npm.exe",
        npm_prefix=prefix,
        specs=(TEST_SPEC,),
        runner=runner,
        environ={"APPDATA": str(tmp_path / "unused")},
    )
    result = manager.install_exact(
        decide_update(PackageState(TEST_SPEC.name, False), "2.0.0")
    )

    assert result.success
    assert len(calls) == 2
    registry_urls = [
        command[command.index("--registry") + 1]
        for command, _ in calls
    ]
    assert registry_urls == [REGISTRY_BASE_URL, REGISTRY_MIRROR_BASE_URL]
    assert all(command[-1] == "@scope/tool@2.0.0" for command, _ in calls)
    assert all(kwargs["shell"] is False for _, kwargs in calls)
    assert "official unavailable" in result.output


def test_install_timeout_retries_with_npmmirror(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    calls: list[list[str]] = []

    def runner(command: list[str], **kwargs: Any) -> Any:
        calls.append(command)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(
                command,
                kwargs["timeout"],
                output=b"official stalled",
            )
        _write_package(prefix, version="2.0.0")
        return SimpleNamespace(returncode=0, stdout="installed", stderr="")

    manager = PackageManager(
        tmp_path / "npm.exe",
        npm_prefix=prefix,
        specs=(TEST_SPEC,),
        runner=runner,
        environ={"APPDATA": str(tmp_path / "unused")},
        install_timeout=0.1,
    )
    result = manager.install_exact(
        decide_update(PackageState(TEST_SPEC.name, False), "2.0.0")
    )

    assert result.success
    assert len(calls) == 2
    assert calls[1][calls[1].index("--registry") + 1] == (
        REGISTRY_MIRROR_BASE_URL
    )


def test_install_prefers_node_and_npm_cli_without_shell(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    node = tmp_path / "node.exe"
    node.write_bytes(b"node")
    npm_cmd = tmp_path / "npm.cmd"
    npm_cmd.write_text("@echo off", encoding="utf-8")
    npm_cli = tmp_path / "node_modules" / "npm" / "bin" / "npm-cli.js"
    npm_cli.parent.mkdir(parents=True)
    npm_cli.write_text("// npm", encoding="utf-8")
    calls: list[list[str]] = []

    def runner(command: list[str], **kwargs: Any) -> Any:
        calls.append(command)
        _write_package(prefix, version="2.0.0")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    manager = PackageManager(
        npm_cmd,
        node_exe=node,
        npm_prefix=prefix,
        specs=(TEST_SPEC,),
        runner=runner,
        environ={"APPDATA": str(tmp_path / "unused")},
    )
    result = manager.install_exact(
        decide_update(PackageState(TEST_SPEC.name, False), "2.0.0")
    )

    assert result.success
    assert calls[0][:2] == [str(node), str(npm_cli)]
    assert "--no-update-notifier" in calls[0]


def test_failed_update_revalidates_usable_old_copy(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    _write_package(prefix, version="1.0.0")

    def runner(command: list[str], **kwargs: Any) -> Any:
        return SimpleNamespace(returncode=1, stdout="", stderr="network down")

    manager = PackageManager(
        tmp_path / "npm.cmd",
        npm_prefix=prefix,
        specs=(TEST_SPEC,),
        runner=runner,
        environ={"APPDATA": str(tmp_path / "unused")},
    )
    old_state = manager.inspect(TEST_SPEC.name)
    result = manager.install_exact(decide_update(old_state, "2.0.0"))

    assert not result.success
    assert result.fallback_available
    assert result.state.complete
    assert result.state.version == "1.0.0"
    assert result.returncode == 1
    assert len(result.error.split("; ")) == 2


def test_failed_update_rejects_changed_complete_copy_as_fallback(
    tmp_path: Path,
) -> None:
    for leftover_version in ("1.5.0", "2.0.0"):
        prefix = tmp_path / leftover_version
        _write_package(prefix, version="1.0.0")

        def runner(command: list[str], **kwargs: Any) -> Any:
            del command, kwargs
            _write_package(prefix, version=leftover_version)
            return SimpleNamespace(returncode=1, stdout="", stderr="install failed")

        manager = PackageManager(
            tmp_path / "npm.cmd",
            npm_prefix=prefix,
            specs=(TEST_SPEC,),
            runner=runner,
            environ={"APPDATA": str(tmp_path / "unused")},
        )
        old_state = PackageState(
            TEST_SPEC.name,
            True,
            version="1.0.0",
        )
        result = manager.install_exact(decide_update(old_state, "2.0.0"))

        assert not result.success
        assert result.state.complete
        assert result.state.version == leftover_version
        assert not result.fallback_available


def test_cancel_terminates_process_tree_and_skips_mirror(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    ready = tmp_path / "npm-started"
    attempts = tmp_path / "npm-attempts"
    child_survived = tmp_path / "npm-child-survived"
    cancel_event = threading.Event()

    child_code = (
        "import pathlib,time;"
        "time.sleep(1.5);"
        f"pathlib.Path({str(child_survived)!r}).write_text('alive')"
    )
    parent_code = (
        "import pathlib,subprocess,sys,time;"
        f"open({str(attempts)!r},'a',encoding='utf-8').write('attempt\\n');"
        f"subprocess.Popen([sys.executable,'-c',{child_code!r}]);"
        f"pathlib.Path({str(ready)!r}).write_text('ready');"
        "time.sleep(30)"
    )
    manager = PackageManager(
        tmp_path / "npm.exe",
        npm_prefix=prefix,
        specs=(TEST_SPEC,),
        environ={**os.environ, "APPDATA": str(tmp_path / "unused")},
        cancel_event=cancel_event,
    )
    manager._npm_command = lambda _arguments: [  # type: ignore[method-assign]
        sys.executable,
        "-c",
        parent_code,
    ]

    def cancel_after_process_starts() -> None:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not ready.exists():
            time.sleep(0.01)
        cancel_event.set()

    canceller = threading.Thread(target=cancel_after_process_starts, daemon=True)
    canceller.start()
    started = time.monotonic()
    result = manager.install_exact(
        decide_update(PackageState(TEST_SPEC.name, False), "2.0.0")
    )
    elapsed = time.monotonic() - started
    canceller.join(timeout=1)

    assert ready.exists()
    assert not result.success
    assert result.error is not None and "cancelled" in result.error
    assert elapsed < 8
    assert attempts.read_text(encoding="utf-8").splitlines() == ["attempt"]
    time.sleep(2)
    assert not child_survived.exists()


def load_tests(
    loader: unittest.TestLoader,
    tests: unittest.TestSuite,
    pattern: str | None,
) -> unittest.TestSuite:
    """Let the suite run with stdlib unittest as well as pytest."""

    del loader, tests, pattern
    suite = unittest.TestSuite()
    no_path_tests = [
        test_decisions_cover_update_keep_ahead_offline_and_missing,
        test_registry_uses_encoded_latest_url_and_etag,
        test_registry_falls_back_from_official_to_npmmirror,
        test_registry_rejected_redirect_falls_back_to_mirror,
        test_registry_broken_http_falls_back_to_mirror,
        test_registry_304_reuses_cached_version,
        test_registry_rejects_untrusted_final_redirect,
        test_registry_rejects_oversized_response,
        test_registry_rejects_untrusted_configured_source,
        test_registry_body_read_obeys_monotonic_deadline,
        test_fetch_many_returns_on_budget_without_executor_workers,
    ]
    path_tests = [
        test_inspect_global_package_reads_manifest_entry_and_build,
        test_inspect_rejects_missing_artifact,
        test_inspect_rejects_bin_path_traversal,
        test_prefix_resolution_finds_existing_appdata_install,
        test_install_uses_exact_version_and_revalidates,
        test_install_retries_exact_version_with_npmmirror,
        test_install_timeout_retries_with_npmmirror,
        test_install_prefers_node_and_npm_cli_without_shell,
        test_failed_update_revalidates_usable_old_copy,
        test_failed_update_rejects_changed_complete_copy_as_fallback,
        test_cancel_terminates_process_tree_and_skips_mirror,
    ]
    for function in no_path_tests:
        suite.addTest(unittest.FunctionTestCase(function))
    for function in path_tests:
        def run_with_temporary_path(
            selected: Any = function,
        ) -> None:
            with tempfile.TemporaryDirectory() as directory:
                selected(Path(directory))

        suite.addTest(
            unittest.FunctionTestCase(
                run_with_temporary_path,
                description=function.__name__,
            )
        )
    return suite


if __name__ == "__main__":
    unittest.main()
