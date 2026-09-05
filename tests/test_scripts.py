"""Exercise PowerShell entry points without installing or building anything."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")


@unittest.skipUnless(POWERSHELL, "PowerShell is unavailable")
class ScriptTests(unittest.TestCase):
    def run_script(self, script: Path, root: Path, **environment: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(script)],
            cwd=root,
            env={**os.environ, **environment},
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
        )

    def test_test_runner_propagates_failure_and_restores_environment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copy2(PROJECT_ROOT / "run_tests.ps1", root)
            tests = root / "tests"
            tests.mkdir()
            (tests / "test_failure.py").write_text(
                "import unittest\nclass Failure(unittest.TestCase):\n"
                "    def test_failure(self): self.fail('intentional failure')\n",
                encoding="utf-8",
            )
            harness = root / "check.ps1"
            harness.write_text(
                "try { & (Join-Path $PSScriptRoot 'run_tests.ps1') -Python $env:TEST_PYTHON }\n"
                "catch {\n"
                "  if ($env:PYTHONPATH -ne 'original-value') { exit 9 }\n"
                "  Write-Output 'failure propagated; environment restored'\n"
                "  exit 1\n"
                "}\nexit 0\n",
                encoding="utf-8",
            )
            result = self.run_script(harness, root, TEST_PYTHON=sys.executable, PYTHONPATH="original-value")
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("environment restored", result.stdout)
            self.assertIn("intentional failure", result.stderr)

    def test_build_stops_at_each_failed_command_even_with_old_output(self) -> None:
        for stage in ("venv", "pip", "PyInstaller", "sign"):
            with self.subTest(stage=stage):
                result, calls = self.run_build(stage)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(calls[-1].split("|")[0], stage)

    def test_build_uses_project_output_directories_from_another_cwd(self) -> None:
        result, calls = self.run_build("")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        build_call = next(call for call in calls if call.startswith("PyInstaller|"))
        self.assertIn("--distpath|", build_call)
        self.assertIn("--workpath|", build_call)
        self.assertIn("--clean", build_call)

    def run_build(self, failure: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project with spaces"
            project.mkdir()
            shutil.copy2(PROJECT_ROOT / "build.ps1", project)
            interpreter = project / ".venv-build" / "Scripts" / "python.exe"
            interpreter.parent.mkdir(parents=True)
            if failure != "venv":
                interpreter.touch()
            output = project / "dist" / "PiWeb.exe"
            output.parent.mkdir()
            output.write_bytes(b"old build")
            calls = root / "calls.txt"
            harness = root / "check.ps1"
            # PowerShell command functions stand in for native programs; no
            # interpreter, pip, PyInstaller or signing tool is actually run.
            harness.write_text(r"""
function py {
    Add-Content -LiteralPath $env:TEST_CALLS -Value 'venv'
    $global:LASTEXITCODE = 7
}
Set-Item -Path ('Function:' + $env:TEST_INTERPRETER) -Value {
    $stage = $args[1]
    Add-Content -LiteralPath $env:TEST_CALLS -Value ($stage + '|' + ($args -join '|'))
    $global:LASTEXITCODE = 0
    if ($stage -eq $env:TEST_FAILURE) { $global:LASTEXITCODE = 7 }
}
function test-sign {
    Add-Content -LiteralPath $env:TEST_CALLS -Value 'sign'
    $global:LASTEXITCODE = 7
}
try {
    $options = @{ Clean = $true }
    if ($env:TEST_FAILURE -eq 'sign') {
        $options.SignTool = 'test-sign'
        $options.CertificateThumbprint = 'test-certificate'
    }
    & $env:TEST_BUILD @options
} catch {
    Write-Output $_
    exit 1
}
exit 0
""", encoding="utf-8")
            result = self.run_script(
                harness, root, TEST_CALLS=str(calls),
                TEST_INTERPRETER=str(interpreter), TEST_FAILURE=failure,
                TEST_BUILD=str(project / "build.ps1"),
            )
            # pwsh writes UTF-8 while Windows PowerShell writes UTF-16 here.
            raw = calls.read_bytes() if calls.exists() else b""
            encoding = "utf-16" if raw.startswith(b"\xff\xfe") else "utf-8-sig"
            return result, raw.decode(encoding).splitlines()
