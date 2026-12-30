<#
.SYNOPSIS
Check synchronous hover handling and GDI growth on an isolated PiWeb preview.
.EXAMPLE
.\tools\smoke_ui_hover.ps1 -Executable .\artifacts\release\dist\PiWeb.exe -Cycles 250
#>
[CmdletBinding()]
param(
    [ValidateRange(1, 5000)][int]$Cycles = 250,
    [string]$Executable,
    [string]$Python,
    [string]$SourceRoot,
    [switch]$AutoUpdateOff,
    [ValidateSet('success', 'starting', 'error', 'stopped', 'custom')]
    [string]$State = 'success',
    [ValidateSet(96, 120, 144)][int]$Dpi,
    [ValidateRange(3, 180)][int]$TimeoutSeconds = 45
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'preview_window.ps1')
$options = @{
    State = $State; AutoUpdateOff = $AutoUpdateOff; Cycles = $Cycles
    Dpi = $Dpi
    Packaged = (-not $Python); Executable = $Executable; Python = $Python; SourceRoot = $SourceRoot
    TimeoutSeconds = $TimeoutSeconds
}
Invoke-PiWebPreview @options
