[CmdletBinding()]
param(
    [string]$Python
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PreviousPythonPath = $env:PYTHONPATH

try {
    $env:PYTHONPATH = Join-Path $ProjectRoot 'src'
    if ($Python) {
        & $Python -m unittest discover -s (Join-Path $ProjectRoot 'tests') -v
    } else {
        py -3.12 -m unittest discover -s (Join-Path $ProjectRoot 'tests') -v
    }
    if ($LASTEXITCODE -ne 0) {
        throw "Tests failed or Python could not start (exit code $LASTEXITCODE)."
    }
} finally {
    $env:PYTHONPATH = $PreviousPythonPath
}
