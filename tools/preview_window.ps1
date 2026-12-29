# Shared only by the two preview entry points. Keep the child environment allowlisted:
# inherited PREFLIGHT_TEST, credentials or a user npm configuration change what runs.
function Invoke-PiWebPreview {
    param(
        [string]$Page, [string]$Theme, [string]$State, [bool]$AutoUpdateOff,
        [int]$Width, [int]$Height, [int]$Dpi, [bool]$Maximized, [int]$Cycles,
        [bool]$Packaged, [string]$Executable, [string]$Python, [string]$SourceRoot,
        [int]$TimeoutSeconds, [string]$OutputPath, [string]$IconOutputPath
    )
    if (-not $SourceRoot) { $SourceRoot = Join-Path $PSScriptRoot '..' }
    $root = (Resolve-Path -LiteralPath $SourceRoot).Path
    if (($Width -or $Height) -and (-not $Width -or -not $Height -or $Maximized)) {
        throw 'Use both -Width and -Height, or -Maximized alone.'
    }
    if ($Python -and ($Executable -or $Packaged)) {
        throw 'Use -Python for source or -Executable for packaged previews.'
    }
    $package = $Packaged -or $Executable
    if ($package) {
        if (-not $Executable) { $Executable = Join-Path $root 'dist\PiWeb.exe' }
        $arguments = ''
    } else {
        if (-not $Python) { $Python = Join-Path $root '.venv-build\Scripts\pythonw.exe' }
        $Executable = $Python
        $arguments = '-B -S "' + (Get-Item -LiteralPath (Join-Path $root 'launcher.py')).FullName + '"'
    }
    $Executable = (Get-Item -LiteralPath $Executable).FullName
    foreach ($destination in @($OutputPath, $IconOutputPath)) {
        if ($destination -and [IO.Path]::GetExtension($destination) -ne '.png') {
            throw 'Preview destinations must be PNG files.'
        }
    }
    if ($OutputPath) { $OutputPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputPath) }
    if ($IconOutputPath) {
        $IconOutputPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($IconOutputPath)
        if ($IconOutputPath -eq $OutputPath) { throw 'Use different image and icon paths.' }
    }

    $scratch = Join-Path $root ('artifacts\preview-' + [guid]::NewGuid().ToString('N'))
    $oldTemp, $oldTmp = $env:TEMP, $env:TMP
    [void][IO.Directory]::CreateDirectory($scratch)
    try {
        $env:TEMP = $env:TMP = $scratch
        if (-not ('PiWebProbe' -as [type])) {
            $refs = @('System.Drawing')
            if ($PSVersionTable.PSEdition -eq 'Core') {
                $refs = @((Get-ChildItem -LiteralPath (Join-Path $PSHOME 'ref') -Filter '*.dll').FullName)
                $refs += Join-Path $PSHOME 'System.Drawing.Common.dll'
            }
            Add-Type -LiteralPath (Join-Path $PSScriptRoot 'PiWebProbe.cs') -ReferencedAssemblies $refs
        }
        $child = @{
            SystemRoot = $env:SystemRoot; WINDIR = $env:SystemRoot
            PATH = "$env:SystemRoot\System32;$env:SystemRoot"
            TEMP = $scratch; TMP = $scratch; HOME = $scratch; USERPROFILE = $scratch
            LOCALAPPDATA = (Join-Path $scratch 'Local'); APPDATA = (Join-Path $scratch 'Roaming')
            PIWEB_LAUNCHER_UI_PREVIEW = '1'
            PIWEB_LAUNCHER_UI_PREVIEW_SECONDS = [string]($TimeoutSeconds + 5)
            PIWEB_LAUNCHER_UI_PREVIEW_AUTO_UPDATE = $(if ($AutoUpdateOff) { '0' } else { '1' })
            PIWEB_PREVIEW_PAGE = $Page.ToLowerInvariant()
            PIWEB_PREVIEW_THEME = $Theme.ToLowerInvariant()
        }
        if (-not $package) { $child.PYTHONPATH = Join-Path $root 'src' }
        if ($Dpi) { $child.PIWEB_PREVIEW_DPI = [string]$Dpi }
        $state = $State.ToLowerInvariant()
        $child.PIWEB_LAUNCHER_UI_PREVIEW_STATE = switch ($state) {
            'busy' { 'starting' }
            { $_ -in 'ready', 'shared' } { 'success' }
            default { $state }
        }
        # The controller owns the legacy custom target. Sending 'ready' too
        # would cause the workbench to skip that scenario entirely.
        if ($state -ne 'custom') {
            $child.PIWEB_PREVIEW_STATE = switch ($state) {
                'starting' { 'busy' }
                'success' { 'ready' }
                default { $state }
            }
        }
        $result = [PiWebProbe]::Run(
            $Executable, $arguments, $scratch, $child, $TimeoutSeconds,
            $Width, $Height, $Dpi, $Maximized, $Cycles, $OutputPath, $IconOutputPath
        )
        if ($Cycles) {
            $result | Format-List
            if ($result.GdiObjectDelta -gt 2) {
                throw "GDI object count grew unexpectedly during hover smoke: $($result.GdiObjectDelta)"
            }
        } else {
            Write-Verbose ($result | Format-List | Out-String)
            Write-Output $OutputPath
            if ($IconOutputPath) { Write-Output $IconOutputPath }
        }
    } finally {
        $env:TEMP, $env:TMP = $oldTemp, $oldTmp
        $resolved = (Resolve-Path -LiteralPath $scratch).Path
        if ($resolved -eq $scratch -and (Split-Path -Parent $resolved) -eq (Join-Path $root 'artifacts')) {
            # A killed process can release its working directory just after
            # the job's active count reaches zero. Bound the sharing retry.
            for ($attempt = 0; $attempt -lt 10; $attempt++) {
                try {
                    Remove-Item -LiteralPath $resolved -Force -Recurse -ErrorAction Stop
                    break
                } catch [IO.IOException] {
                    if ($attempt -eq 9) { throw }
                    Start-Sleep -Milliseconds 50
                }
            }
        }
    }
}
