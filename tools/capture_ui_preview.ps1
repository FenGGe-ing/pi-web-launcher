<#
.SYNOPSIS
Capture a private PiWeb preview. Sizes are logical pixels at 96 DPI.
.EXAMPLE
.\tools\capture_ui_preview.ps1 -Python .\.venv-build\Scripts\python.exe -Page settings -Theme dark -Width 960 -Height 640 -Dpi 120
.EXAMPLE
.\tools\capture_ui_preview.ps1 -Packaged -Executable .\artifacts\release\dist\PiWeb.exe -State shared -OutputPath .\artifacts\shared.png
.NOTES
-SourceRoot selects the working tree for launcher.py, src and temporary files.
-Dpi simulates the preview layout scale in a supporting UI. Omit it for actual
monitor DPI. -Verbose reports both DPIs, physical bounds, radius and owner PIDs.
Normal windows are saved as RGBA using the verified native region. Use
-Maximized without -Width or -Height for a square, fully opaque screenshot.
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
    [ValidateSet('service', 'updates', 'logs', 'settings')]
    [string]$Page = 'service',
    [ValidateSet('light', 'dark')]
    [string]$Theme = 'light',
    [ValidateSet('ready', 'stopped', 'error', 'busy', 'shared', 'success', 'starting', 'custom')]
    [string]$State = 'success',
    [ValidateRange(320, 4096)][int]$Width,
    [ValidateRange(240, 4096)][int]$Height,
    [ValidateRange(96, 288)][int]$Dpi,
    [switch]$Maximized,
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
    Page = $Page; Theme = $Theme; State = $State; AutoUpdateOff = $AutoUpdateOff
    Width = $Width; Height = $Height; Dpi = $Dpi; Maximized = $Maximized
    Packaged = $Packaged; Executable = $Executable; Python = $Python; SourceRoot = $SourceRoot
    TimeoutSeconds = $TimeoutSeconds; OutputPath = $OutputPath; IconOutputPath = $IconOutputPath
}
Invoke-PiWebPreview @options
