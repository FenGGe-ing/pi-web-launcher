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
    [ValidateSet('service', 'updates', 'logs', 'settings')]
    [string]$Page = 'service',
    [ValidateSet('light', 'dark')]
    [string]$Theme = 'light',
    [ValidateSet('ready', 'stopped', 'error', 'busy', 'shared')]
    [string]$State = 'ready',
    [ValidateRange(320, 4096)][int]$Width,
    [ValidateRange(240, 4096)][int]$Height,
    [ValidateRange(96, 288)][int]$Dpi,
    [switch]$Maximized,
    [ValidateRange(3, 180)][int]$TimeoutSeconds = 45
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'preview_window.ps1')
$options = @{
    Page = $Page; Theme = $Theme; State = $State; Cycles = $Cycles
    Width = $Width; Height = $Height; Dpi = $Dpi; Maximized = $Maximized
    Packaged = (-not $Python); Executable = $Executable; Python = $Python; SourceRoot = $SourceRoot
    TimeoutSeconds = $TimeoutSeconds
}
Invoke-PiWebPreview @options
