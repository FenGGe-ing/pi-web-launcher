param(
    [int]$Cycles = 250
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$executable = Join-Path $projectRoot "dist\PiWeb.exe"
if (-not (Test-Path -LiteralPath $executable)) {
    throw "Packaged launcher was not found: $executable"
}

if (-not ("PiWebHoverNative" -as [type])) {
    Add-Type @"
using System;
using System.Runtime.InteropServices;
using System.Text;

public static class PiWebHoverNative
{
    private delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [DllImport("user32.dll")]
    private static extern bool EnumWindows(EnumWindowsProc callback, IntPtr lParam);

    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint processId);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetClassName(IntPtr hWnd, StringBuilder className, int maxCount);

    [DllImport("user32.dll")]
    private static extern bool IsWindowVisible(IntPtr hWnd);

    [DllImport("user32.dll")]
    public static extern bool PostMessage(IntPtr hWnd, uint message, IntPtr wParam, IntPtr lParam);

    [DllImport("user32.dll")]
    public static extern uint GetGuiResources(IntPtr process, uint flags);

    public static IntPtr FindPiWebWindow()
    {
        IntPtr found = IntPtr.Zero;
        EnumWindows(delegate (IntPtr hWnd, IntPtr lParam)
        {
            if (!IsWindowVisible(hWnd))
                return true;
            var className = new StringBuilder(128);
            GetClassName(hWnd, className, className.Capacity);
            if (className.ToString() != "PiWebLauncherModernWindow_v2")
                return true;
            found = hWnd;
            return false;
        }, IntPtr.Zero);
        return found;
    }

    public static uint GetWindowProcessId(IntPtr hWnd)
    {
        uint processId;
        GetWindowThreadProcessId(hWnd, out processId);
        return processId;
    }
}
"@
}

$oldPreview = $env:PIWEB_LAUNCHER_UI_PREVIEW
$oldPreviewSeconds = $env:PIWEB_LAUNCHER_UI_PREVIEW_SECONDS
$oldPreviewState = $env:PIWEB_LAUNCHER_UI_PREVIEW_STATE
$process = $null
$windowProcess = $null
$handle = [IntPtr]::Zero
try {
    $env:PIWEB_LAUNCHER_UI_PREVIEW = "1"
    $env:PIWEB_LAUNCHER_UI_PREVIEW_SECONDS = "20"
    $env:PIWEB_LAUNCHER_UI_PREVIEW_STATE = "success"
    $process = Start-Process `
        -FilePath $executable `
        -WorkingDirectory $projectRoot `
        -WindowStyle Normal `
        -PassThru

    $deadline = [DateTime]::UtcNow.AddSeconds(6)
    while ([DateTime]::UtcNow -lt $deadline) {
        Start-Sleep -Milliseconds 100
        $handle = [PiWebHoverNative]::FindPiWebWindow()
        if ($handle -ne [IntPtr]::Zero) {
            break
        }
    }
    if ($handle -eq [IntPtr]::Zero) {
        throw "PiWeb hover smoke window did not appear"
    }

    Start-Sleep -Milliseconds 1500
    $windowProcessId = [PiWebHoverNative]::GetWindowProcessId($handle)
    $windowProcess = Get-Process -Id $windowProcessId
    $before = [PiWebHoverNative]::GetGuiResources($windowProcess.Handle, 0)

    $points = @(
        @(260, 58),
        @(260, 116),
        @(70, 284),
        @(176, 284),
        @(310, 284),
        @(425, 284),
        @(450, 24),
        @(482, 24)
    )
    for ($cycle = 0; $cycle -lt $Cycles; $cycle++) {
        foreach ($point in $points) {
            $x = [int]$point[0]
            $y = [int]$point[1]
            $lParam = [IntPtr](($y -shl 16) -bor ($x -band 0xFFFF))
            [void][PiWebHoverNative]::PostMessage(
                $handle,
                0x0200,
                [IntPtr]::Zero,
                $lParam
            )
        }
        [void][PiWebHoverNative]::PostMessage(
            $handle,
            0x02A3,
            [IntPtr]::Zero,
            [IntPtr]::Zero
        )
    }

    Start-Sleep -Milliseconds 1200
    $after = [PiWebHoverNative]::GetGuiResources($windowProcess.Handle, 0)
    $delta = [int]$after - [int]$before
    [pscustomobject]@{
        Cycles = $Cycles
        MouseMessages = $Cycles * ($points.Count + 1)
        GdiObjectsBefore = $before
        GdiObjectsAfter = $after
        GdiObjectDelta = $delta
    } | Format-List
    if ($delta -gt 2) {
        throw "GDI object count grew unexpectedly during hover smoke: $delta"
    }
}
finally {
    if ($handle -ne [IntPtr]::Zero) {
        [void][PiWebHoverNative]::PostMessage(
            $handle,
            0x0010,
            [IntPtr]::Zero,
            [IntPtr]::Zero
        )
    }
    if ($process) {
        $process.Refresh()
        if (-not $process.HasExited -and -not $process.WaitForExit(2500)) {
            Stop-Process -Id $process.Id
        }
    }
    $env:PIWEB_LAUNCHER_UI_PREVIEW = $oldPreview
    $env:PIWEB_LAUNCHER_UI_PREVIEW_SECONDS = $oldPreviewSeconds
    $env:PIWEB_LAUNCHER_UI_PREVIEW_STATE = $oldPreviewState
}
