"""Windows-only integration checks. Never enter the launcher controller or use global input."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which("powershell.exe")

# The wrapper exits immediately, like a launcher that transfers ownership.
# Only the grandchild creates a window. Both processes belong to the new job.
WRAPPER = """
import subprocess, sys
from pathlib import Path
subprocess.Popen([sys.executable, '-B', '-S', str(Path(__file__).with_name('child.py'))])
"""


@unittest.skipUnless(os.name == "nt" and POWERSHELL, "Windows PowerShell required")
class PreviewTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory(prefix="preview test #")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        (self.root / "launcher.py").write_text(WRAPPER, encoding="utf-8")

    def run_tool(self, child: str, invocation: str) -> subprocess.CompletedProcess[str]:
        (self.root / "child.py").write_text(child, encoding="utf-8")
        harness = self.root / "test.ps1"
        harness.write_text(
            "$ErrorActionPreference = 'Stop'\n"
            "$options = @{ Python = $env:TEST_PYTHON; SourceRoot = $PSScriptRoot }\n"
            + invocation, encoding="utf-8",
        )
        env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "PATH")}
        env.update(
            TEST_PYTHON=sys.executable, TEST_TOOLS=str(ROOT / "tools"),
            HOME=str(self.root), USERPROFILE=str(self.root), TEMP=str(self.root), TMP=str(self.root),
            APPDATA=str(self.root), LOCALAPPDATA=str(self.root),
            PIWEB_LAUNCHER_PREFLIGHT_TEST="1", TEST_PRIVATE="must not reach the preview",
        )
        result = subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
            cwd=self.root, env=env, capture_output=True, timeout=40, text=True, errors="replace",
        )
        self.assertFalse(list((self.root / "artifacts").glob("preview-*")), result.stderr)
        return result

    def test_grandchild_and_rgba_corners(self) -> None:
        child = f"""
import os, sys
from pathlib import Path
assert os.environ['PIWEB_LAUNCHER_UI_PREVIEW'] == '1'
assert os.environ['PIWEB_PREVIEW_PAGE'] == 'settings'
assert os.environ['PIWEB_PREVIEW_THEME'] == 'dark'
assert os.environ['PIWEB_PREVIEW_STATE'] == 'busy'
assert os.environ['PIWEB_LAUNCHER_UI_PREVIEW_STATE'] == 'starting'
assert os.environ['PIWEB_LAUNCHER_UI_PREVIEW_AUTO_UPDATE'] == '0'
assert os.environ['PIWEB_PREVIEW_DPI'] == '96'
assert not {{'TEST_PRIVATE', 'PIWEB_LAUNCHER_PREFLIGHT_TEST'}}.intersection(os.environ)
assert Path.cwd() == Path.home() == Path(os.environ['TEMP'])
assert Path(os.environ['LOCALAPPDATA']).parent == Path.cwd()
sys.path.insert(0, {str(ROOT / "src")!r})
from piweb_launcher.ui import ModernPiWebWindow
Path(__file__).with_name('pid').write_text(str(os.getpid()))
ModernPiWebWindow().run()
"""
        result = self.run_tool(child, r"""
$capture = Join-Path $env:TEST_TOOLS 'capture_ui_preview.ps1'
$output = Join-Path $PSScriptRoot 'result.png'
$log = & $capture @options -Verbose -Page settings -Theme dark -State busy -AutoUpdateOff -Dpi 96 -OutputPath $output -IconOutputPath icon.png 4>&1 | Out-String
if (!(Test-Path -LiteralPath 'icon.png')) { throw 'Missing icon' }
if ($log -notmatch ('WindowPid\s*:\s*' + (Get-Content -LiteralPath 'pid') + '\b')) { throw $log }
if ($log -notmatch 'Radius\s*:\s*(\d+)') { throw $log }
$check = Join-Path $env:TEST_TOOLS 'check_ui_corners.ps1'
$result = & $check -Path $output -Radius $Matches[1] -OutputPath corners.png
if ($result.FractionalPixels -le 0 -or !(Test-Path -LiteralPath 'corners.png')) { throw 'No antialiasing' }
try { & $check -Path $output -Radius 0 -OutputPath wrong.png; throw 'Accepted clipped corners' }
catch { if ($_ -notmatch 'Unexpected alpha') { throw } }
""")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_timeout_releases_child_and_saves_nothing(self) -> None:
        result = self.run_tool("""
import time
from pathlib import Path
with Path(__file__).with_name('held').open('w'):
    time.sleep(60)
""", r"""
& (Join-Path $env:TEST_TOOLS 'capture_ui_preview.ps1') @options -TimeoutSeconds 3 -OutputPath result.png
""")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Timed out", result.stderr)
        self.assertFalse((self.root / "result.png").exists())
        (self.root / "held").unlink()  # Fails on Windows if the child is still holding it open.

    def test_early_exit_is_reported_without_a_window_fallback(self) -> None:
        result = self.run_tool("raise SystemExit(9)", r"""
& (Join-Path $env:TEST_TOOLS 'smoke_ui_hover.ps1') @options -Cycles 1
""")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("exited before creating a window", result.stderr)

    def test_legacy_custom_target_is_not_overridden_by_ready(self) -> None:
        # The workbench takes precedence when the new scenario variable is set.
        result = self.run_tool("""
import os
from pathlib import Path
Path(__file__).with_name('scenario').write_text(
    os.environ['PIWEB_LAUNCHER_UI_PREVIEW_STATE'] + '/' + os.environ.get('PIWEB_PREVIEW_STATE', '')
)
""", r"""
& (Join-Path $env:TEST_TOOLS 'capture_ui_preview.ps1') @options -State custom
""")
        self.assertIn("exited before creating a window", result.stderr)
        self.assertEqual((self.root / "scenario").read_text(), "custom/")

    def test_invalid_size_is_rejected_before_launch(self) -> None:
        result = self.run_tool("raise SystemExit(1)", r"""
& (Join-Path $env:TEST_TOOLS 'smoke_ui_hover.ps1') @options -Width 960 -Maximized
""")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Use both -Width and -Height", result.stderr)

    def test_scratch_cleanup_retries_locks_and_reports_permanent_errors(self) -> None:
        result = self.run_tool("", r"""
. (Join-Path $env:TEST_TOOLS 'preview_window.ps1')
$parent = Join-Path $PSScriptRoot 'artifacts'
$scratch = Join-Path $parent ('preview-' + [guid]::NewGuid().ToString('N'))
$mei = [IO.Directory]::CreateDirectory((Join-Path $scratch '_MEI123'))
$dll = Join-Path $mei.FullName 'test.dll'
$handle = [IO.File]::Open($dll, 'CreateNew', 'ReadWrite', 'None')
$script:retries = 0
function Start-Sleep {
    param($Milliseconds)
    $script:retries++
    if ($script:retries -eq 2) { $handle.Dispose() }
}
try { Remove-PiWebPreviewScratch -Parent $parent -Scratch $scratch }
finally { $handle.Dispose() }
if ($script:retries -ne 2 -or (Test-Path -LiteralPath $scratch)) { throw 'lock retry failed' }
[void][IO.Directory]::CreateDirectory($mei.FullName)
[IO.File]::WriteAllText($dll, 'read-only')
[IO.File]::SetAttributes($dll, 'ReadOnly')
try {
    Remove-PiWebPreviewScratch -Parent $parent -Scratch $scratch
    throw 'Suppressed a permanent error'
} catch {
    if ($_ -notmatch 'after 25 attempts' -or !([IO.File]::GetAttributes($dll) -band 1)) { throw }
} finally { [IO.File]::SetAttributes($dll, 'Normal') }
Remove-PiWebPreviewScratch -Parent $parent -Scratch $scratch
$unrelated = [IO.Directory]::CreateDirectory((Join-Path $parent 'other'))
try { Remove-PiWebPreviewScratch -Parent $parent -Scratch $unrelated.FullName; throw 'Removed sibling' }
catch { if ($_ -notmatch 'refusing to remove' -or !(Test-Path $unrelated.FullName)) { throw } }
""")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
