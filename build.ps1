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
}

& $Python -m pip install --disable-pip-version-check -r (Join-Path $ProjectRoot 'requirements-build.txt')

if ($Clean) {
    & $Python -m PyInstaller --clean --noconfirm (Join-Path $ProjectRoot 'PiWeb.spec')
} else {
    & $Python -m PyInstaller --noconfirm (Join-Path $ProjectRoot 'PiWeb.spec')
}

$Output = Join-Path $ProjectRoot 'dist\PiWeb.exe'
if (-not (Test-Path -LiteralPath $Output)) {
    throw "PyInstaller did not produce $Output"
}

if ($SignTool -and $CertificateThumbprint) {
    & $SignTool sign /sha1 $CertificateThumbprint /fd SHA256 /tr 'http://timestamp.digicert.com' /td SHA256 $Output
}

Get-Item -LiteralPath $Output | Select-Object FullName, Length, LastWriteTime
