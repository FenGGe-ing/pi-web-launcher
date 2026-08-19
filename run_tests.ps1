[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PreviousPythonPath = $env:PYTHONPATH

try {
    $env:PYTHONPATH = Join-Path $ProjectRoot 'src'
    py -3.12 -m unittest discover -s (Join-Path $ProjectRoot 'tests') -v
} finally {
    $env:PYTHONPATH = $PreviousPythonPath
}
