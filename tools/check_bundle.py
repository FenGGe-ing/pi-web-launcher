"""Run the packaged offline preflight in a disposable build-only profile."""

import os
import subprocess
import sys
import tempfile
from pathlib import Path


def check(executable: Path, scratch: Path) -> int:
    with tempfile.TemporaryDirectory(dir=scratch, prefix="check-") as folder:
        system = os.environ["SystemRoot"]
        env = dict.fromkeys(("TEMP", "TMP", "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA"), folder)
        env.update(
            SystemRoot=system,
            WINDIR=system,
            PATH=system + r"\System32;" + system,
            PIWEB_LAUNCHER_BUNDLE_TEST="1",
            PIWEB_LAUNCHER_SMOKE_TEST="1",  # older builds must never enter normal startup
        )
        result = subprocess.run([str(executable.resolve(strict=True))], cwd=folder, env=env, timeout=30)
        if result.returncode:
            print({10: "TLS context initialization failed", 11: "Local package check failed"}.get(
                result.returncode, "Unexpected bundled launcher exit"
            ), file=sys.stderr)
        return result.returncode


if __name__ == "__main__":
    raise SystemExit(check(Path(sys.argv[1]), Path(sys.argv[2])))
