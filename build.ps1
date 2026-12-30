<#
.SYNOPSIS
Build the portable PiWeb executable. By default use the project build and dist directories.
.EXAMPLE
.\build.ps1 -Python .\.venv-build\Scripts\python.exe -OutputRoot .\artifacts\release-2.2.1 -Clean
.NOTES
Use -Python with an existing interpreter that already has requirements-build.txt
installed. This skips environment creation and installation. -OutputRoot places
dist, build, cache, temp and any new venv together, away from the old release.
#>
[CmdletBinding()]
param(
    [switch]$Clean,
    [string]$SignTool,
    [string]$CertificateThumbprint,
    [string]$OutputRoot,
    [string]$Python
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
if ($OutputRoot) {
    $OutputRoot = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputRoot)
} else {
    $OutputRoot = $ProjectRoot
}
$Dist = Join-Path $OutputRoot 'dist'
$Work = Join-Path $OutputRoot 'build'
$Output = Join-Path $Dist 'PiWeb.exe'
$UseExistingPython = [bool]$Python
if ($UseExistingPython) {
    $Python = (Get-Item -LiteralPath $Python).FullName
} else {
    $VenvRoot = Join-Path $OutputRoot '.venv-build'
    $Python = Join-Path $VenvRoot 'Scripts\python.exe'
}

# --clean also clears PyInstaller's per-user cache unless explicitly redirected.
$PreviousTemp, $PreviousTmp, $PreviousCache = $env:TEMP, $env:TMP, $env:PYINSTALLER_CONFIG_DIR
$PreviousPythonPath, $PreviousBytecode, $PreviousUserSite = $env:PYTHONPATH, $env:PYTHONDONTWRITEBYTECODE, $env:PYTHONNOUSERSITE
Push-Location -LiteralPath $ProjectRoot
try {
    $env:TEMP = $env:TMP = [IO.Directory]::CreateDirectory((Join-Path $Work 'temp')).FullName
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $Work 'cache'
    $env:PYTHONPATH = Join-Path $ProjectRoot 'src'
    $env:PYTHONDONTWRITEBYTECODE = $env:PYTHONNOUSERSITE = '1'
    if (-not $UseExistingPython) {
        if (-not (Test-Path -LiteralPath $Python)) {
            py -3.12 -m venv $VenvRoot
            if ($LASTEXITCODE -ne 0) {
                throw "Could not create the build environment (exit code $LASTEXITCODE)."
            }
        }
        & $Python -m pip install --disable-pip-version-check --no-cache-dir -r (Join-Path $ProjectRoot 'requirements-build.txt')
        if ($LASTEXITCODE -ne 0) {
            throw "Build dependency installation failed (exit code $LASTEXITCODE)."
        }
    }

    $BuildArguments = @(
        '-m', 'PyInstaller', '--noconfirm',
        '--distpath', $Dist,
        '--workpath', $Work
    )
    if ($Clean) { $BuildArguments += '--clean' }
    & $Python @BuildArguments (Join-Path $ProjectRoot 'PiWeb.spec')
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed (exit code $LASTEXITCODE)."
    }
    if (-not (Test-Path -LiteralPath $Output -PathType Leaf)) {
        throw "PyInstaller did not produce $Output"
    }
    # Test the extracted EXE itself before signing. Source tests alone cannot
    # catch data files the interpreter needs but PyInstaller did not collect.
    & $Python -I -B -S (Join-Path $ProjectRoot 'tools\check_bundle.py') $Output $env:TEMP
    if ($LASTEXITCODE -ne 0) {
        throw "Bundled preflight failed (exit code $LASTEXITCODE)."
    }
} finally {
    Pop-Location
    $env:TEMP, $env:TMP, $env:PYINSTALLER_CONFIG_DIR = $PreviousTemp, $PreviousTmp, $PreviousCache
    $env:PYTHONPATH, $env:PYTHONDONTWRITEBYTECODE, $env:PYTHONNOUSERSITE = $PreviousPythonPath, $PreviousBytecode, $PreviousUserSite
}

if ($SignTool -and $CertificateThumbprint) {
    & $SignTool sign /sha1 $CertificateThumbprint /fd SHA256 /tr 'http://timestamp.digicert.com' /td SHA256 $Output
    if ($LASTEXITCODE -ne 0) {
        throw "Executable signing failed (exit code $LASTEXITCODE)."
    }
}

Get-Item -LiteralPath $Output | Select-Object FullName, Length, LastWriteTime
