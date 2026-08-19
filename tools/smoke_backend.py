"""Manual integration smoke test for the direct PiWeb Node invocation."""

from __future__ import annotations

import json
import socket
import tempfile
from pathlib import Path

from piweb_launcher.backend import BackendManager
from piweb_launcher.models import PIWEB_PACKAGE, RuntimeInfo
from piweb_launcher.packages import PackageManager
from piweb_launcher.runtime import RuntimeManager


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def main() -> int:
    runtime_manager = RuntimeManager(Path.cwd(), state={})
    node = runtime_manager.resolve_node()
    git = runtime_manager.resolve_git()
    runtime = RuntimeInfo(
        node_exe=node.node_exe,
        npm_cmd=node.npm_cmd,
        npx_cmd=node.npx_cmd,
        npm_prefix=node.npm_prefix,
        node_version=node.node_version,
        git_exe=git.git_exe,
        bash_exe=git.bash_exe,
        git_version=git.git_version,
    )
    if runtime.node_exe is None or runtime.npm_cmd is None:
        raise RuntimeError("Node.js/npm is unavailable")
    packages = PackageManager(
        runtime.npm_cmd,
        node_exe=runtime.node_exe,
        npm_prefix=runtime.npm_prefix,
    )
    piweb = packages.inspect(PIWEB_PACKAGE.name)
    if not piweb.complete or piweb.entry_path is None:
        raise RuntimeError(f"PiWeb is unavailable: {piweb.reason}")

    port = _free_port()
    log_path = Path(tempfile.gettempdir()) / "PiWebLauncher-backend-smoke.log"
    backend = BackendManager(log_path, readiness_timeout=30)
    try:
        started = backend.start(
            runtime,
            piweb.entry_path,
            "127.0.0.1",
            port,
            runtime_manager.environment_for(runtime),
            extra_args=("--no-open",),
        )
        print(
            json.dumps(
                {
                    "started": started,
                    "url": backend.url,
                    "pid": backend.pid,
                    "error": backend.last_error,
                    "log": str(log_path),
                },
                ensure_ascii=False,
            )
        )
        return 0 if started else 1
    finally:
        backend.stop()


if __name__ == "__main__":
    raise SystemExit(main())
