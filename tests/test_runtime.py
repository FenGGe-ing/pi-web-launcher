from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import zipfile
from http.client import BadStatusLine, IncompleteRead
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from piweb_launcher.models import LauncherState
from piweb_launcher.runtime import (
    DownloadArtifact,
    GIT_EMERGENCY_RELEASE,
    GIT_RELEASE_API,
    NODE_EMERGENCY_RELEASE,
    RuntimeCancelledError,
    RuntimeDownloadError,
    RuntimeManager,
    RuntimeSecurityError,
)


class Response:
    def __init__(
        self,
        body: bytes,
        url: str,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._stream = io.BytesIO(body)
        self._url = url
        self.status = status
        self.headers = (
            headers if headers is not None else {"Content-Length": str(len(body))}
        )

    def read(self, amount: int = -1) -> bytes:
        return self._stream.read(amount)

    def geturl(self) -> str:
        return self._url

    def close(self) -> None:
        self._stream.close()


class URLMap:
    def __init__(
        self,
        responses: dict[
            str,
            list[Response | BaseException] | Response | BaseException,
        ],
    ) -> None:
        self.responses = {
            key: value if isinstance(value, list) else [value]
            for key, value in responses.items()
        }
        self.requests: list[str] = []
        self.timeouts: list[float] = []

    def __call__(self, request: Any, *, timeout: float) -> Response:
        url = request.full_url
        self.requests.append(url)
        self.timeouts.append(timeout)
        response = self.responses[url].pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TimedResponse(Response):
    def __init__(
        self,
        body: bytes,
        url: str,
        clock: FakeClock,
        *,
        seconds_per_read: float,
        chunk_size: int,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(body, url, headers=headers)
        self._clock = clock
        self._seconds_per_read = seconds_per_read
        self._chunk_size = chunk_size

    def read(self, amount: int = -1) -> bytes:
        self._clock.advance(self._seconds_per_read)
        return self._stream.read(min(amount, self._chunk_size))


class CancellingResponse(Response):
    def __init__(self, body: bytes, url: str, cancel_event: threading.Event) -> None:
        super().__init__(body, url)
        self._cancel_event = cancel_event

    def read(self, amount: int = -1) -> bytes:
        chunk = super().read(amount)
        if chunk:
            self._cancel_event.set()
        return chunk


class ReadOneResponse(Response):
    def __init__(self, body: bytes, url: str) -> None:
        super().__init__(body, url)
        self.read1_calls = 0

    def read(self, amount: int = -1) -> bytes:
        raise AssertionError("bounded network reads should prefer read1")

    def read1(self, amount: int = -1) -> bytes:
        self.read1_calls += 1
        return self._stream.read(amount)


def touch_node_toolchain(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for name in ("node.exe", "npm.cmd", "npx.cmd"):
        (root / name).write_bytes(b"tool")


def node_runner(version: str = "v22.19.0"):
    calls: list[list[str]] = []

    def run(command: list[str], **kwargs: Any) -> Any:
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout=version + "\n", stderr="")

    return run, calls


def build_node_zip(version: str = "24.1.0") -> bytes:
    stream = io.BytesIO()
    root = f"node-v{version}-win-x64"
    with zipfile.ZipFile(stream, "w") as bundle:
        bundle.writestr(f"{root}/node.exe", b"signed-node")
        bundle.writestr(f"{root}/npm.cmd", b"@echo npm")
        bundle.writestr(f"{root}/npx.cmd", b"@echo npx")
        bundle.writestr(f"{root}/npm.ps1", b"npm ps1")
        bundle.writestr(f"{root}/npx.ps1", b"npx ps1")
    return stream.getvalue()


class RuntimeManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.root = Path(self._temporary.name)

    def tearDown(self) -> None:
        self._temporary.cleanup()

    def manager(self, **kwargs: Any) -> RuntimeManager:
        return RuntimeManager(
            self.root,
            local_app_data=self.root / "Local",
            app_data=self.root / "Roaming",
            require_signatures=False,
            **kwargs,
        )

    def test_cached_node_avoids_version_subprocess(self) -> None:
        node_root = self.root / "node"
        touch_node_toolchain(node_root)
        run, calls = node_runner()
        state = {
            "runtime": {
                "node_exe": str(node_root / "node.exe"),
                "npm_cmd": str(node_root / "npm.cmd"),
                "npx_cmd": str(node_root / "npx.cmd"),
                "node_version": "22.19.0",
                "npm_prefix": str(self.root / "npm"),
            }
        }
        manager = self.manager(
            state=state,
            run_command=run,
            which=lambda _: None,
        )

        info = manager.resolve_node()

        self.assertEqual(info.node_exe, (node_root / "node.exe").resolve())
        self.assertEqual(info.node_version, "22.19.0")
        self.assertEqual(info.npm_prefix, self.root / "npm")
        # Legacy cache entries are verified once, then unchanged files can
        # take the fast path without spawning another version probe.
        self.assertEqual(len(calls), 1)
        calls.clear()
        self.assertEqual(manager.resolve_node(), info)
        self.assertEqual(calls, [])

    def test_changed_cached_node_is_revalidated(self) -> None:
        node_root = self.root / "node"
        touch_node_toolchain(node_root)
        run, calls = node_runner("v24.1.0")
        state = {}
        manager = self.manager(
            state=state,
            run_command=run,
            which=lambda _: str(node_root / "node.exe"),
        )
        self.assertEqual(manager.resolve_node().node_version, "24.1.0")
        (node_root / "node.exe").write_bytes(b"replacement-node")

        updated_run, updated_calls = node_runner("v24.2.0")
        # Reopen the manager to exercise the persisted cache across launches.
        reopened = self.manager(state=state, run_command=updated_run, which=lambda _: None)
        self.assertEqual(reopened.resolve_node().node_version, "24.2.0")
        self.assertEqual(len(updated_calls), 1)

    def test_broken_cached_node_is_not_reused(self) -> None:
        node_root = self.root / "node"
        touch_node_toolchain(node_root)
        run, _ = node_runner()
        state = {}
        manager = self.manager(
            state=state, run_command=run,
            which=lambda _: str(node_root / "node.exe"),
        )
        self.assertIsNotNone(manager.resolve_node().node_exe)
        (node_root / "node.exe").write_bytes(b"damaged")

        def broken(*args: Any, **kwargs: Any) -> Any:
            raise OSError("not a valid executable")

        reopened = self.manager(state=state, run_command=broken, which=lambda _: None)
        self.assertIsNone(reopened.resolve_node().node_exe)

    def test_resolve_node_reuses_compatible_path_install(self) -> None:
        node_root = self.root / "system-node"
        touch_node_toolchain(node_root)
        run, calls = node_runner("v23.2.1")
        manager = self.manager(
            run_command=run,
            which=lambda name: (
                str(node_root / "node.exe") if name.startswith("node") else None
            ),
        )

        info = manager.resolve_node()

        self.assertEqual(info.node_version, "23.2.1")
        self.assertFalse(info.node_managed)
        self.assertEqual(len(calls), 1)

    def test_incompatible_system_node_falls_back_to_managed(self) -> None:
        system = self.root / "system"
        touch_node_toolchain(system)
        managed = self.root / "Local" / "Programs" / "NodeJS"
        touch_node_toolchain(managed)

        def run(command: list[str], **kwargs: Any) -> Any:
            version = "v20.0.0" if Path(command[0]).parent == system else "v22.19.0"
            return SimpleNamespace(returncode=0, stdout=version, stderr="")

        manager = self.manager(
            run_command=run,
            which=lambda name: (
                str(system / "node.exe") if name.startswith("node") else None
            ),
        )

        info = manager.resolve_node()

        self.assertEqual(info.node_exe, (managed / "node.exe").resolve())
        self.assertTrue(info.node_managed)
        self.assertIn("低于最低要求", info.warnings[0])

    def test_reused_managed_node_survives_user_path_write_denial(self) -> None:
        managed = self.root / "Local" / "Programs" / "NodeJS"
        touch_node_toolchain(managed)
        run, calls = node_runner()
        state = {}
        self.manager(state=state, run_command=run, which=lambda _: None).resolve_node()

        def denied(value: str) -> None:
            raise PermissionError("read-only PATH")

        env = {"PATH": "original"}
        manager = self.manager(
            state=state,
            run_command=run,
            which=lambda _: None,
            environ=env,
            read_user_path=lambda: "",
            write_user_path=denied,
            broadcast_environment=lambda: self.fail("unexpected broadcast"),
        )
        info = manager.ensure_node()

        self.assertTrue(info.node_managed)
        self.assertFalse(info.path_changed)
        self.assertIn("read-only PATH", info.warnings[0])
        self.assertEqual(len(calls), 1)
        self.assertEqual(env["PATH"], "original")
        self.assertTrue(manager.environment_for(info)["PATH"].startswith(str(managed)))

    def test_hkcu_path_is_normalized_deduplicated_and_broadcast(self) -> None:
        written: list[str] = []
        broadcasts: list[bool] = []
        env = {
            "LOCALAPPDATA": str(self.root / "Local"),
            "PATH": str(self.root / "NODE") + ";" + str(self.root / "other"),
        }
        manager = self.manager(
            environ=env,
            read_user_path=lambda: (
                str(self.root / "node")
                + "\\;"
                + str(self.root / "Other")
                + ";"
                + str(self.root / "OTHER")
                + "\\"
            ),
            write_user_path=written.append,
            broadcast_environment=lambda: broadcasts.append(True),
        )

        changed = manager.ensure_user_path(
            (self.root / "NODE", self.root / "Roaming" / "npm")
        )

        self.assertTrue(changed)
        self.assertEqual(len(written), 1)
        parts = written[0].split(";")
        self.assertEqual(parts[0], str(self.root / "NODE"))
        self.assertEqual(parts[1], str(self.root / "Roaming" / "npm"))
        self.assertEqual(sum("other" in part.lower() for part in parts), 1)
        self.assertEqual(broadcasts, [True])
        self.assertEqual(env["PATH"].split(";")[0], str(self.root / "NODE"))

    def test_install_node_downloads_checks_and_atomically_deploys(self) -> None:
        version = "24.1.0"
        archive = build_node_zip(version)
        filename = f"node-v{version}-win-x64.zip"
        index = json.dumps(
            [
                {
                    "version": f"v{version}",
                    "lts": "Krypton",
                    "files": ["win-x64-zip"],
                }
            ]
        ).encode()
        checksums = (
            f"{hashlib.sha256(archive).hexdigest()}  {filename}\n".encode()
        )
        index_url = "https://nodejs.org/dist/index.json"
        checksum_url = f"https://nodejs.org/dist/v{version}/SHASUMS256.txt"
        archive_url = f"https://nodejs.org/dist/v{version}/{filename}"
        urls = URLMap(
            {
                index_url: Response(index, index_url),
                checksum_url: Response(checksums, checksum_url),
                archive_url: Response(archive, archive_url),
            }
        )
        run, _ = node_runner("v24.1.0")
        user_path: list[str] = []
        manager = RuntimeManager(
            self.root,
            local_app_data=self.root / "Local",
            app_data=self.root / "Roaming",
            run_command=run,
            which=lambda _: None,
            urlopen=urls,
            signature_verifier=lambda path: path.name == "node.exe",
            require_signatures=True,
            read_user_path=lambda: "",
            write_user_path=user_path.append,
            broadcast_environment=lambda: None,
        )

        info = manager.install_node_for_user()

        self.assertEqual(info.node_version, version)
        self.assertTrue(info.node_managed)
        self.assertTrue(info.path_changed)
        self.assertEqual(
            info.node_exe,
            (self.root / "Local/Programs/NodeJS/node.exe").resolve(),
        )
        self.assertFalse((info.node_exe.parent / "npm.ps1").exists())
        self.assertTrue((info.node_exe.parent / "npm.cmd").is_file())
        self.assertIn(str(self.root / "Roaming/npm"), user_path[0])
        self.assertEqual(urls.requests, [index_url, checksum_url, archive_url])

    def test_node_metadata_falls_back_from_official_to_npmmirror(self) -> None:
        version = "24.2.0"
        filename = f"node-v{version}-win-x64.zip"
        digest = "a" * 64
        official_index = "https://nodejs.org/dist/index.json"
        mirror_index = "https://npmmirror.com/mirrors/node/index.json"
        official_checksums = (
            f"https://nodejs.org/dist/v{version}/SHASUMS256.txt"
        )
        mirror_checksums = (
            f"https://npmmirror.com/mirrors/node/v{version}/SHASUMS256.txt"
        )
        index = json.dumps(
            [
                {
                    "version": f"v{version}",
                    "lts": True,
                    "files": ["win-x64-zip"],
                }
            ]
        ).encode()
        urls = URLMap(
            {
                official_index: urllib.error.URLError("official unavailable"),
                mirror_index: Response(index, mirror_index),
                official_checksums: urllib.error.URLError("official unavailable"),
                mirror_checksums: Response(
                    f"{digest}  {filename}\n".encode(), mirror_checksums
                ),
            }
        )
        manager = self.manager(urlopen=urls)

        artifact = manager._resolve_node_artifact()

        self.assertEqual(artifact.version, version)
        self.assertEqual(artifact.sha256, digest)
        self.assertEqual(
            urls.requests,
            [
                official_index,
                mirror_index,
                official_checksums,
                mirror_checksums,
            ],
        )
        self.assertEqual(
            artifact.urls,
            (
                f"https://nodejs.org/dist/v{version}/{filename}",
                f"https://npmmirror.com/mirrors/node/v{version}/{filename}",
            ),
        )

    def test_node_metadata_total_failure_uses_pinned_emergency_release(self) -> None:
        official_index = "https://nodejs.org/dist/index.json"
        mirror_index = "https://npmmirror.com/mirrors/node/index.json"
        urls = URLMap(
            {
                official_index: urllib.error.URLError("offline"),
                mirror_index: urllib.error.URLError("offline"),
            }
        )
        manager = self.manager(urlopen=urls)

        artifact = manager._resolve_node_artifact()

        self.assertEqual(artifact.version, NODE_EMERGENCY_RELEASE["version"])
        self.assertEqual(artifact.filename, NODE_EMERGENCY_RELEASE["filename"])
        self.assertEqual(artifact.sha256, NODE_EMERGENCY_RELEASE["sha256"])
        self.assertEqual(urls.requests, [official_index, mirror_index])

    def test_broken_http_metadata_tries_mirror_then_pinned_release(self) -> None:
        official = "https://nodejs.org/dist/index.json"
        mirror = "https://npmmirror.com/mirrors/node/index.json"
        response = Response(b"", mirror)
        urls = URLMap({official: BadStatusLine("broken"), mirror: response})
        with patch.object(response, "read", side_effect=IncompleteRead(b"[")):
            artifact = self.manager(urlopen=urls)._resolve_node_artifact()

        self.assertEqual(artifact.version, NODE_EMERGENCY_RELEASE["version"])
        self.assertEqual(urls.requests, [official, mirror])
        self.assertTrue(response._stream.closed)

    def test_truncated_http_download_retries_verified_mirror(self) -> None:
        official = "https://nodejs.org/dist/runtime.zip"
        mirror = "https://npmmirror.com/mirrors/node/runtime.zip"
        payload = b"complete artifact"
        response = Response(payload, official)
        urls = URLMap({official: response, mirror: Response(payload, mirror)})
        artifact = DownloadArtifact(
            version="24.1.0",
            filename="runtime.zip",
            urls=(official, mirror),
            sha256=hashlib.sha256(payload).hexdigest(),
            trusted_hosts=frozenset({"nodejs.org", "npmmirror.com"}),
            kind="zip",
        )
        target = self.root / artifact.filename
        with patch.object(response, "read", side_effect=[b"part", IncompleteRead(b"")]):
            self.manager(urlopen=urls)._download_artifact(artifact, target)

        self.assertEqual(target.read_bytes(), payload)
        self.assertEqual(urls.requests, [official, mirror])
        self.assertFalse(target.with_suffix(".zip.part").exists())

    def test_cancelled_metadata_does_not_open_any_source(self) -> None:
        cancel_event = threading.Event()
        cancel_event.set()
        urls = URLMap({})
        manager = self.manager(urlopen=urls, cancel_event=cancel_event)

        with self.assertRaises(RuntimeCancelledError):
            manager._resolve_node_artifact()

        self.assertEqual(urls.requests, [])

    def test_metadata_prefers_single_transport_reads(self) -> None:
        url = "https://nodejs.org/dist/index.json"
        response = ReadOneResponse(b"[]", url)
        manager = self.manager(urlopen=URLMap({url: response}))

        payload = manager._request_bytes(
            url,
            trusted_hosts=frozenset({"nodejs.org"}),
            max_bytes=1024,
            timeout=10,
        )

        self.assertEqual(payload, b"[]")
        self.assertGreaterEqual(response.read1_calls, 1)

    def test_metadata_body_obeys_total_deadline(self) -> None:
        url = "https://nodejs.org/dist/index.json"
        clock = FakeClock()
        response = TimedResponse(
            b"1234",
            url,
            clock,
            seconds_per_read=6,
            chunk_size=1,
        )
        manager = self.manager(urlopen=URLMap({url: response}), monotonic=clock)

        with self.assertRaises(RuntimeDownloadError):
            manager._request_bytes(
                url,
                trusted_hosts=frozenset({"nodejs.org"}),
                max_bytes=1024,
                timeout=10,
            )

    def test_slow_node_source_switches_after_two_eta_windows(self) -> None:
        official = "https://nodejs.org/dist/v24.1.0/node-v24.1.0-win-x64.zip"
        mirror = (
            "https://npmmirror.com/mirrors/node/v24.1.0/"
            "node-v24.1.0-win-x64.zip"
        )
        payload = b"mirror artifact"
        clock = FakeClock()
        urls = URLMap(
            {
                official: TimedResponse(
                    b"very slow official body",
                    official,
                    clock,
                    seconds_per_read=3.1,
                    chunk_size=1,
                    headers={"Content-Length": "10000"},
                ),
                mirror: Response(payload, mirror),
            }
        )
        manager = self.manager(urlopen=urls, monotonic=clock)
        artifact = DownloadArtifact(
            version="24.1.0",
            filename="node-v24.1.0-win-x64.zip",
            urls=(official, mirror),
            sha256=hashlib.sha256(payload).hexdigest(),
            trusted_hosts=frozenset(
                {"nodejs.org", "npmmirror.com", "cdn.npmmirror.com"}
            ),
            kind="zip",
        )
        target = self.root / artifact.filename
        statuses: list[str] = []

        manager._download_artifact(artifact, target, statuses.append)

        self.assertEqual(target.read_bytes(), payload)
        self.assertEqual(urls.requests, [official, mirror])
        self.assertEqual(urls.timeouts, [10.0, 10.0])
        self.assertTrue(any("下载源过慢" in status for status in statuses))
        self.assertFalse(target.with_suffix(target.suffix + ".part").exists())

    def test_cancelled_download_does_not_fall_back_to_next_source(self) -> None:
        official = "https://nodejs.org/dist/runtime.zip"
        mirror = "https://npmmirror.com/mirrors/node/runtime.zip"
        payload = b"runtime payload"
        cancel_event = threading.Event()
        urls = URLMap(
            {
                official: CancellingResponse(payload, official, cancel_event),
                mirror: Response(payload, mirror),
            }
        )
        manager = self.manager(urlopen=urls, cancel_event=cancel_event)
        artifact = DownloadArtifact(
            version="test",
            filename="runtime.zip",
            urls=(official, mirror),
            sha256=hashlib.sha256(payload).hexdigest(),
            trusted_hosts=frozenset(
                {"nodejs.org", "npmmirror.com", "cdn.npmmirror.com"}
            ),
            kind="zip",
        )
        target = self.root / artifact.filename

        with self.assertRaises(RuntimeCancelledError):
            manager._download_artifact(artifact, target)

        self.assertEqual(urls.requests, [official])
        self.assertFalse(target.exists())
        self.assertFalse(target.with_suffix(target.suffix + ".part").exists())

    def test_download_hard_limits_cover_known_and_unknown_lengths(self) -> None:
        cases = (
            ("known", {"Content-Length": "20"}, 120.0),
            ("unknown", {}, 90.0),
        )
        for label, headers, minimum_elapsed in cases:
            with self.subTest(label=label):
                official = f"https://nodejs.org/dist/{label}.zip"
                mirror = f"https://npmmirror.com/mirrors/node/{label}.zip"
                payload = f"mirror-{label}".encode()
                clock = FakeClock()
                urls = URLMap(
                    {
                        official: TimedResponse(
                            b"x" * 20,
                            official,
                            clock,
                            seconds_per_read=9.5,
                            chunk_size=1,
                            headers=headers,
                        ),
                        mirror: Response(payload, mirror),
                    }
                )
                manager = self.manager(
                    urlopen=urls,
                    monotonic=clock,
                    download_eta_limit=float("inf"),
                )
                artifact = DownloadArtifact(
                    version="test",
                    filename=f"{label}.zip",
                    urls=(official, mirror),
                    sha256=hashlib.sha256(payload).hexdigest(),
                    trusted_hosts=frozenset(
                        {"nodejs.org", "npmmirror.com", "cdn.npmmirror.com"}
                    ),
                    kind="zip",
                )
                target = self.root / f"download-{label}.zip"

                manager._download_artifact(artifact, target)

                self.assertGreater(clock.now, minimum_elapsed)
                self.assertEqual(target.read_bytes(), payload)
                self.assertEqual(urls.requests, [official, mirror])

    def test_node_bad_hash_does_not_replace_existing_install(self) -> None:
        version = "24.1.0"
        archive = build_node_zip(version)
        filename = f"node-v{version}-win-x64.zip"
        index_url = "https://nodejs.org/dist/index.json"
        checksum_url = f"https://nodejs.org/dist/v{version}/SHASUMS256.txt"
        primary = f"https://nodejs.org/dist/v{version}/{filename}"
        mirror = f"https://npmmirror.com/mirrors/node/v{version}/{filename}"
        urls = URLMap(
            {
                index_url: Response(
                    json.dumps(
                        [
                            {
                                "version": f"v{version}",
                                "lts": True,
                                "files": ["win-x64-zip"],
                            }
                        ]
                    ).encode(),
                    index_url,
                ),
                checksum_url: Response(
                    (("0" * 64) + f"  {filename}\n").encode(), checksum_url
                ),
                primary: Response(archive, primary),
                mirror: Response(archive, mirror),
            }
        )
        old_root = self.root / "Local/Programs/NodeJS"
        touch_node_toolchain(old_root)
        (old_root / "keep.txt").write_text("old", encoding="utf-8")
        manager = self.manager(urlopen=urls)

        with self.assertRaises(RuntimeDownloadError):
            manager.install_node_for_user()

        self.assertEqual(
            (old_root / "keep.txt").read_text(encoding="utf-8"), "old"
        )

    def test_safe_zip_rejects_path_traversal(self) -> None:
        archive = self.root / "bad.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("../escape.exe", b"bad")

        with self.assertRaises(RuntimeSecurityError):
            RuntimeManager._safe_extract_zip(archive, self.root / "out")

        self.assertFalse((self.root / "escape.exe").exists())

    def test_cancelled_extract_and_deploy_leave_existing_runtime_untouched(self) -> None:
        archive = self.root / "node.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("node-v24.1.0-win-x64/node.exe", b"node")
        cancel_event = threading.Event()
        cancel_event.set()
        destination = self.root / "extracted"

        with self.assertRaises(RuntimeCancelledError):
            RuntimeManager._safe_extract_zip(
                archive, destination, cancel_event
            )

        self.assertFalse(destination.exists())

        source = self.root / "new-runtime"
        target = self.root / "installed-runtime"
        source.mkdir()
        target.mkdir()
        (source / "version.txt").write_text("new", encoding="utf-8")
        (target / "version.txt").write_text("old", encoding="utf-8")

        with self.assertRaises(RuntimeCancelledError):
            RuntimeManager._deploy_directory(source, target, cancel_event)

        self.assertEqual(
            (target / "version.txt").read_text(encoding="utf-8"), "old"
        )
        self.assertEqual(
            (source / "version.txt").read_text(encoding="utf-8"), "new"
        )

    def test_untrusted_final_download_redirect_is_rejected(self) -> None:
        url = "https://nodejs.org/dist/index.json"
        manager = self.manager(
            urlopen=URLMap(
                {url: Response(b"[]", "https://evil.example/index.json")}
            )
        )

        with self.assertRaises(RuntimeSecurityError):
            manager._resolve_node_artifact()

    def test_system_git_requires_paired_bash(self) -> None:
        git_root = self.root / "Git"
        git = git_root / "cmd" / "git.exe"
        bash = git_root / "bin" / "bash.exe"
        git.parent.mkdir(parents=True)
        bash.parent.mkdir(parents=True)
        git.write_bytes(b"git")
        bash.write_bytes(b"bash")

        def run(command: list[str], **kwargs: Any) -> Any:
            return SimpleNamespace(
                returncode=0,
                stdout="git version 2.50.1.windows.1",
                stderr="",
            )

        manager = self.manager(
            run_command=run,
            which=lambda name: str(git) if name.startswith("git") else None,
        )

        info = manager.resolve_git()

        self.assertEqual(info.git_exe, git.resolve())
        self.assertEqual(info.bash_exe, bash.resolve())
        self.assertEqual(info.git_version, "2.50.1")
        self.assertFalse(info.git_managed)

    def test_git_without_its_own_bash_is_not_reused(self) -> None:
        git = self.root / "git-only" / "cmd" / "git.exe"
        unrelated_bash = self.root / "unrelated" / "bash.exe"
        git.parent.mkdir(parents=True)
        unrelated_bash.parent.mkdir(parents=True)
        git.write_bytes(b"git")
        unrelated_bash.write_bytes(b"bash")

        def which(name: str) -> str | None:
            if name.startswith("git"):
                return str(git)
            if name.startswith("bash"):
                return str(unrelated_bash)
            return None

        manager = self.manager(which=which)

        info = manager.resolve_git()

        self.assertIsNone(info.git_exe)
        self.assertIsNone(info.bash_exe)

    def test_cached_git_is_revalidated_before_reuse(self) -> None:
        git_root = self.root / "cached-git"
        git = git_root / "cmd" / "git.exe"
        bash = git_root / "bin" / "bash.exe"
        git.parent.mkdir(parents=True)
        bash.parent.mkdir(parents=True)
        git.write_bytes(b"blocked git")
        bash.write_bytes(b"bash")
        calls: list[list[str]] = []

        def run(command: list[str], **kwargs: Any) -> Any:
            calls.append(command)
            return SimpleNamespace(returncode=1, stdout="", stderr="blocked")

        manager = self.manager(
            state={
                "runtime": {
                    "git_exe": str(git),
                    "bash_exe": str(bash),
                    "git_version": "2.55.0",
                }
            },
            run_command=run,
            which=lambda _: None,
        )

        info = manager.resolve_git()

        self.assertIsNone(info.git_exe)
        self.assertEqual(calls, [[str(git.resolve()), "--version"]])

    def test_git_staging_probe_retries_after_first_timeout(self) -> None:
        git_root = self.root / "staged-git"
        git = git_root / "cmd" / "git.exe"
        bash = git_root / "bin" / "bash.exe"
        git.parent.mkdir(parents=True)
        bash.parent.mkdir(parents=True)
        git.write_bytes(b"git")
        bash.write_bytes(b"bash")
        attempts = 0

        def run(command: list[str], **kwargs: Any) -> Any:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return SimpleNamespace(
                returncode=0,
                stdout="git version 2.55.0.windows.3",
                stderr="",
            )

        manager = self.manager(run_command=run)

        info, error = manager._probe_git_detailed(
            git,
            bash,
            managed=True,
            expected="2.55.0.3",
            timeout=20,
            attempts=2,
        )

        self.assertIsNotNone(info)
        self.assertIsNone(error)
        self.assertEqual(attempts, 2)

    def test_portable_git_download_order_is_official_then_mirrors(self) -> None:
        tag = "v2.55.0.windows.3"
        filename = "PortableGit-2.55.0.3-64-bit.7z.exe"
        digest = "b" * 64
        official = (
            "https://github.com/git-for-windows/git/releases/download/"
            f"{tag}/{filename}"
        )
        release = json.dumps(
            {
                "tag_name": tag,
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": filename,
                        "browser_download_url": official,
                        "digest": f"sha256:{digest}",
                    }
                ],
            }
        ).encode()
        urls = URLMap({GIT_RELEASE_API: Response(release, GIT_RELEASE_API)})
        manager = self.manager(urlopen=urls)

        artifact = manager._resolve_portable_git_artifact()

        self.assertEqual(artifact.sha256, digest)
        self.assertEqual(artifact.urls[0], official)
        self.assertEqual(
            artifact.urls[1],
            f"https://mirrors.huaweicloud.com/git-for-windows/{tag}/{filename}",
        )
        self.assertEqual(
            artifact.urls[2],
            "https://registry.npmmirror.com/-/binary/"
            f"git-for-windows/{tag}/{filename}",
        )

    def test_portable_git_metadata_failure_uses_pinned_release(self) -> None:
        urls = URLMap(
            {GIT_RELEASE_API: urllib.error.URLError("github unavailable")}
        )
        manager = self.manager(urlopen=urls)

        artifact = manager._resolve_portable_git_artifact()

        self.assertEqual(artifact.version, GIT_EMERGENCY_RELEASE["version"])
        self.assertEqual(artifact.filename, GIT_EMERGENCY_RELEASE["filename"])
        self.assertEqual(artifact.sha256, GIT_EMERGENCY_RELEASE["sha256"])
        self.assertTrue(artifact.urls[0].startswith("https://github.com/"))
        self.assertIn("mirrors.huaweicloud.com", artifact.urls[1])
        self.assertIn("registry.npmmirror.com", artifact.urls[2])

    def test_portable_git_extractor_cancellation_terminates_process_tree(self) -> None:
        class CancelAfterLaunch:
            def __init__(self) -> None:
                self.checks = 0

            def is_set(self) -> bool:
                self.checks += 1
                return self.checks >= 3

        class FakeProcess:
            pid = 4321

            def __init__(self) -> None:
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def communicate(self, timeout: float | None = None) -> tuple[str, str]:
                if self.returncode is None:
                    raise subprocess.TimeoutExpired(["portable-git.exe"], timeout)
                return "", ""

            def kill(self) -> None:
                self.returncode = -9

        cancel_event = CancelAfterLaunch()
        process = FakeProcess()
        manager = self.manager(cancel_event=cancel_event)
        terminated: list[int] = []

        def terminate_tree(target: FakeProcess) -> None:
            terminated.append(target.pid)
            target.returncode = -1

        manager._terminate_process_tree = terminate_tree  # type: ignore[method-assign]
        with patch("piweb_launcher.runtime.subprocess.Popen", return_value=process):
            with self.assertRaises(RuntimeCancelledError):
                manager._run_portable_git_extractor(
                    ["portable-git.exe", "-y"], timeout=240
                )

        self.assertEqual(terminated, [process.pid])

    def test_portable_git_install_uses_staging_validation(self) -> None:
        payload = b"signed self extracting portable git"
        url = "https://github.com/git-for-windows/git/releases/download/v2/x.exe"
        artifact = DownloadArtifact(
            version="2.50.1",
            filename="PortableGit-2.50.1-64-bit.7z.exe",
            urls=(url,),
            sha256=hashlib.sha256(payload).hexdigest(),
            trusted_hosts=frozenset(
                {"github.com", "release-assets.githubusercontent.com"}
            ),
            kind="self-extracting-7z",
        )
        verified: list[str] = []

        def run(command: list[str], **kwargs: Any) -> Any:
            if command[0].endswith(".7z.exe"):
                # Git for Windows 2.55 SFX ignores -o and creates PortableGit
                # beside the downloaded archive.
                output = Path(command[0]).parent / "PortableGit"
                (output / "cmd").mkdir(parents=True)
                (output / "bin").mkdir(parents=True)
                (output / "cmd/git.exe").write_bytes(b"signed git")
                (output / "bin/bash.exe").write_bytes(b"bash")
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(
                returncode=0,
                stdout="git version 2.50.1.windows.1",
                stderr="",
            )

        manager = RuntimeManager(
            self.root,
            local_app_data=self.root / "Local",
            app_data=self.root / "Roaming",
            run_command=run,
            which=lambda _: None,
            urlopen=URLMap({url: Response(payload, url)}),
            portable_git_resolver=lambda: artifact,
            signature_verifier=lambda path: not verified.append(path.name),
            require_signatures=True,
        )

        info = manager.install_portable_git()

        self.assertTrue(info.git_managed)
        self.assertEqual(info.git_version, "2.50.1")
        self.assertEqual(
            info.git_exe,
            (
                self.root
                / "Local/PiWebLauncher/runtime/PortableGit/cmd/git.exe"
            ).resolve(),
        )
        self.assertEqual(verified, [artifact.filename, "git.exe"])

    def test_launcher_state_dataclass_is_supported(self) -> None:
        node_root = self.root / "node"
        touch_node_toolchain(node_root)
        state = LauncherState(
            runtime={
                "node_exe": str(node_root / "node.exe"),
                "npm_cmd": str(node_root / "npm.cmd"),
                "npx_cmd": str(node_root / "npx.cmd"),
                "node_version": "22.19.0",
            },
            npm_prefix=str(self.root / "selected-prefix"),
        )

        run, calls = node_runner()
        manager = self.manager(state=state, run_command=run)

        info = manager.resolve_node()

        self.assertEqual(info.npm_prefix, self.root / "selected-prefix")
        self.assertEqual(len(calls), 1)
        self.assertEqual(manager.resolve_node(), info)
        self.assertEqual(len(calls), 1)

    def test_authenticode_subject_common_name_is_exact(self) -> None:
        self.assertEqual(
            RuntimeManager._subject_common_name(
                "CN=OpenJS Foundation, O=OpenJS Foundation, C=US"
            ),
            "OpenJS Foundation",
        )
        self.assertEqual(
            RuntimeManager._subject_common_name(
                "O=Example, CN=Johannes Schindelin, C=DE"
            ),
            "Johannes Schindelin",
        )
        self.assertEqual(RuntimeManager._subject_common_name("O=No CN"), "")


if __name__ == "__main__":
    unittest.main()
