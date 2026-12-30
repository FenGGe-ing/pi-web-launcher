<#
.SYNOPSIS
Capture the compact launcher on a private desktop at its native size.
.EXAMPLE
.\tools\capture_ui_preview.ps1 -Python .\.venv-build\Scripts\python.exe -State custom -Dpi 120
.EXAMPLE
.\tools\capture_ui_preview.ps1 -Executable .\artifacts\release\dist\PiWeb.exe -State starting -OutputPath .\artifacts\starting.png
.NOTES
-SourceRoot selects the working tree for launcher.py, src and temporary files.
-Dpi simulates the preview layout scale in a supporting UI. Omit it for actual
monitor DPI. -Verbose reports both DPIs, physical bounds, radius and owner PIDs.
PrintWindow captures the application's static drawing, not a desktop composite.
Only the rounded corners of the verified native window region have transparency.
No desktop switching, global input, user profile or pre-existing process is used.
#>
[CmdletBinding()]
param(
    [string]$OutputPath,
    [string]$IconOutputPath,
    [switch]$Packaged,
    [string]$Executable,
    [string]$Python,
    [string]$SourceRoot,
    [switch]$AutoUpdateOff,
    [ValidateSet('success', 'starting', 'error', 'stopped', 'custom')]
    [string]$State = 'success',
    [ValidateSet(96, 120, 144)][int]$Dpi,
    [ValidateRange(3, 180)][int]$TimeoutSeconds = 15
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'preview_window.ps1')
if (-not $OutputPath) {
    $kind = if ($Packaged -or $Executable) { 'packaged-' } else { '' }
    $base = if ($SourceRoot) { $SourceRoot } else { Join-Path $PSScriptRoot '..' }
    $OutputPath = Join-Path $base "artifacts\ui-preview-$kind$State.png"
}
$options = @{
    State = $State; AutoUpdateOff = $AutoUpdateOff
    Dpi = $Dpi
    Packaged = $Packaged; Executable = $Executable; Python = $Python; SourceRoot = $SourceRoot
    TimeoutSeconds = $TimeoutSeconds; OutputPath = $OutputPath; IconOutputPath = $IconOutputPath
}
Invoke-PiWebPreview @options
