"""Exercise PowerShell entry points without installing or building anything."""

from __future__ import annotations

import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from piweb_launcher import __version__


PROJECT_ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")


class VersionTests(unittest.TestCase):
    def test_offline_bundle_check_catches_missing_ssl_data_and_uses_an_empty_prefix(self) -> None:
        check = runpy.run_path(str(PROJECT_ROOT / "launcher.py"))["_check_bundle"]
        with patch("ssl.create_default_context", side_effect=FileNotFoundError):
            self.assertEqual(check(), 10)
        with patch("piweb_launcher.packages.PackageManager.inspect_all", side_effect=OSError):
            self.assertEqual(check(), 11)
        with patch("socket.create_connection") as connect, patch("subprocess.run") as run:
            self.assertEqual(check(), 0)
            connect.assert_not_called()
            run.assert_not_called()

    def test_python_package_and_pe_resources_agree(self) -> None:
        metadata = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text("utf-8"))
        self.assertEqual(metadata["project"]["version"], __version__)
        manifest = ET.parse(PROJECT_ROOT / "app.manifest")
        identity = manifest.find("{urn:schemas-microsoft-com:asm.v1}assemblyIdentity")
        self.assertEqual(identity.get("version"), f"{__version__}.0")
        resource = (PROJECT_ROOT / "version_info.txt").read_text("utf-8")
        parts = tuple(map(int, __version__.split("."))) + (0,)
        for name in ("filevers", "prodvers"):
            self.assertIn(f"{name}={parts}", resource)
        for name in ("FileVersion", "ProductVersion"):
            self.assertIn(f"StringStruct('{name}', '{__version__}')", resource)


@unittest.skipUnless(POWERSHELL, "PowerShell is unavailable")
class ScriptTests(unittest.TestCase):
    def run_script(self, script: Path, root: Path, **environment: str) -> subprocess.CompletedProcess[str]:
        env = {name: os.environ[name] for name in ("SystemRoot", "WINDIR", "PATH", "COMSPEC", "PATHEXT")
               if name in os.environ}
        env.update(HOME=str(root), USERPROFILE=str(root), APPDATA=str(root),
                   LOCALAPPDATA=str(root), TEMP=str(root), TMP=str(root), PYTHONNOUSERSITE="1")
        return subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
            cwd=root,
            env={**env, **environment},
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
        for stage in ("venv", "pip", "PyInstaller", "bundle", "sign"):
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

    def test_build_into_separate_directory_does_not_install_or_touch_previous_exe(self) -> None:
        result, calls = self.run_build("", isolated=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([call.split("|")[0] for call in calls], ["PyInstaller", "bundle"])
        self.assertIn("restored", result.stdout)

    def run_build(self, failure: str, *, isolated: bool = False) -> tuple[subprocess.CompletedProcess[str], list[str]]:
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
    if ($args[0] -eq '-I') {
        $stage = 'bundle'
        if ($args[3] -notlike '*\tools\check_bundle.py' -or
            $args[4] -ne (Join-Path $env:TEST_ROOT 'dist\PiWeb.exe') -or
            $args[5] -ne (Join-Path $env:TEST_ROOT 'build\temp')) { throw 'wrong bundle test' }
    }
    Add-Content -LiteralPath $env:TEST_CALLS -Value ($stage + '|' + ($args -join '|'))
    $global:LASTEXITCODE = 0
    if ($stage -eq $env:TEST_FAILURE) { $global:LASTEXITCODE = 7 }
    if ($stage -eq 'PyInstaller') {
        $dist = $args[1 + $args.IndexOf('--distpath')]
        $work = $args[1 + $args.IndexOf('--workpath')]
        if ($dist -ne (Join-Path $env:TEST_ROOT 'dist')) { throw 'wrong dist' }
        if ($work -ne (Join-Path $env:TEST_ROOT 'build')) { throw 'wrong work' }
        if ($env:PYINSTALLER_CONFIG_DIR -ne (Join-Path $work 'cache')) { throw 'wrong cache' }
        if ($env:TEMP -ne (Join-Path $work 'temp')) { throw 'wrong temp' }
        if ($global:LASTEXITCODE -eq 0) {
            [void][IO.Directory]::CreateDirectory($dist)
            [IO.File]::WriteAllText((Join-Path $dist 'PiWeb.exe'), 'new build')
        }
    }
}
function test-sign {
    Add-Content -LiteralPath $env:TEST_CALLS -Value 'sign'
    $global:LASTEXITCODE = 7
}
try {
    $options = @{ Clean = $true }
    $before = $env:TEMP
    if ($env:TEST_ISOLATED -eq '1') {
        $options.Python = $env:TEST_INTERPRETER
        $options.OutputRoot = 'isolated #2'
    }
    if ($env:TEST_FAILURE -eq 'sign') {
        $options.SignTool = 'test-sign'
        $options.CertificateThumbprint = 'test-certificate'
    }
    & $env:TEST_BUILD @options | Out-Null
    if ($env:TEMP -ne $before -or $env:PYINSTALLER_CONFIG_DIR -ne 'unchanged') { exit 8 }
    Write-Output 'restored'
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
                TEST_ISOLATED=str(int(isolated)), PYINSTALLER_CONFIG_DIR="unchanged",
                TEST_ROOT=str(root / "isolated #2" if isolated else project),
            )
            if isolated:
                self.assertEqual(output.read_bytes(), b"old build")
                self.assertTrue((root / "isolated #2" / "dist" / "PiWeb.exe").is_file(), result.stdout + result.stderr)
            # pwsh writes UTF-8 while Windows PowerShell writes UTF-16 here.
            raw = calls.read_bytes() if calls.exists() else b""
            encoding = "utf-16" if raw.startswith(b"\xff\xfe") else "utf-8-sig"
            return result, raw.decode(encoding).splitlines()
