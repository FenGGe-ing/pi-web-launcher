function Remove-PiWebPreviewScratch {
    param([string]$Parent, [string]$Scratch)
    # A process may have exited a moment before Windows releases an extracted
    # onefile DLL. Retry both sharing violations and transient access denials.
    for ($attempt = 1; $attempt -le 25; $attempt++) {
        if (-not (Test-Path -LiteralPath $Scratch -PathType Container -ErrorAction Stop)) { return }
        $resolved = (Resolve-Path -LiteralPath $Scratch -ErrorAction Stop).Path
        if ($resolved -ne $Scratch -or (Split-Path -Parent $resolved) -ne $Parent -or
            (Split-Path -Leaf $resolved) -notmatch '^preview-[0-9a-f]{32}$' -or
            ((Get-Item -LiteralPath $Parent).Attributes -band [IO.FileAttributes]::ReparsePoint) -or
            ((Get-Item -LiteralPath $resolved).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Unexpected preview directory; refusing to remove $Scratch"
        }
        try {
            # Directory.Delete treats nested reparse points as links. Never
            # change permissions, clear read-only flags or follow junctions.
            [IO.Directory]::Delete($resolved, $true)
            return
        } catch [IO.IOException], [UnauthorizedAccessException] {
            if ($attempt -eq 25) {
                throw "Could not remove preview directory $resolved after $attempt attempts: $($_.Exception.GetBaseException().Message)"
            }
            Start-Sleep -Milliseconds 150
        }
    }
}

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

    $parent = Join-Path $root 'artifacts'
    $scratch = Join-Path $parent ('preview-' + [guid]::NewGuid().ToString('N'))
    $oldTemp, $oldTmp = $env:TEMP, $env:TMP
    if ([IO.Directory]::CreateDirectory($parent).Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "Refusing to create a preview under a redirected directory: $parent"
    }
    [void](New-Item -ItemType Directory -Path $scratch -ErrorAction Stop)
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
        Remove-PiWebPreviewScratch -Parent $parent -Scratch $scratch
    }
}
