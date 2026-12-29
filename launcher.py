"""PyInstaller entry point for the PiWeb launcher."""

import os

from piweb_launcher.app import main


def _check_bundle() -> int:
    """Exercise the offline part of preflight without a window, network or npm."""
    import ssl
    import tempfile
    from pathlib import Path

    from piweb_launcher.packages import PackageManager

    try:
        context = ssl.create_default_context()
        if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
            return 10
    except Exception:
        return 10
    try:
        with tempfile.TemporaryDirectory() as folder:
            prefix = Path(folder) / "npm"
            manager = PackageManager(prefix / "npm.cmd", environ={"APPDATA": folder})
            plan = manager.plan(manager.inspect_all(), {})
            if manager.npm_prefix != prefix or not plan or any(p.can_launch for p in plan.values()):
                return 11
    except Exception:
        return 11
    return 0


if __name__ == "__main__":
    if os.environ.get("PIWEB_LAUNCHER_BUNDLE_TEST") == "1":
        raise SystemExit(_check_bundle())
    raise SystemExit(main())
