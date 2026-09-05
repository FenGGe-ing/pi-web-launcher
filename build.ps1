[CmdletBinding()]
param(
    [switch]$Clean,
    [string]$SignTool,
    [string]$CertificateThumbprint
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvRoot = Join-Path $ProjectRoot '.venv-build'
$Python = Join-Path $VenvRoot 'Scripts\python.exe'

if (-not (Test-Path -LiteralPath $Python)) {
    py -3.12 -m venv $VenvRoot
    if ($LASTEXITCODE -ne 0) {
        throw "Could not create the build environment (exit code $LASTEXITCODE)."
    }
}

& $Python -m pip install --disable-pip-version-check -r (Join-Path $ProjectRoot 'requirements-build.txt')
if ($LASTEXITCODE -ne 0) {
    throw "Build dependency installation failed (exit code $LASTEXITCODE)."
}

$BuildArguments = @(
    '-m', 'PyInstaller', '--noconfirm',
    '--distpath', (Join-Path $ProjectRoot 'dist'),
    '--workpath', (Join-Path $ProjectRoot 'build')
)

if ($Clean) {
    $BuildArguments += '--clean'
}
& $Python @BuildArguments (Join-Path $ProjectRoot 'PiWeb.spec')
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed (exit code $LASTEXITCODE)."
}

$Output = Join-Path $ProjectRoot 'dist\PiWeb.exe'
if (-not (Test-Path -LiteralPath $Output)) {
    throw "PyInstaller did not produce $Output"
}

if ($SignTool -and $CertificateThumbprint) {
    & $SignTool sign /sha1 $CertificateThumbprint /fd SHA256 /tr 'http://timestamp.digicert.com' /td SHA256 $Output
    if ($LASTEXITCODE -ne 0) {
        throw "Executable signing failed (exit code $LASTEXITCODE)."
    }
}

Get-Item -LiteralPath $Output | Select-Object FullName, Length, LastWriteTime
