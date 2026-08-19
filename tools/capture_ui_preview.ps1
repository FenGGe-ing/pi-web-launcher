param(
    [string]$OutputPath = "",
    [string]$IconOutputPath = "",
    [switch]$Packaged,
    [switch]$AutoUpdateOff,
    [ValidateSet("success", "starting", "error", "stopped", "custom")]
    [string]$State = "success"
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $OutputPath) {
    if ($Packaged) {
        $fileName = "ui-preview-packaged-$State.png"
    }
    else {
        $fileName = "ui-preview-$State.png"
    }
    $OutputPath = Join-Path $projectRoot "artifacts\$fileName"
}
$outputDirectory = Split-Path -Parent $OutputPath
New-Item -ItemType Directory -Path $outputDirectory -Force | Out-Null

Add-Type -AssemblyName System.Drawing
if (-not ("PiWebCaptureNative" -as [type])) {
    Add-Type @"
using System;
using System.Runtime.InteropServices;

public static class PiWebCaptureNative
{
    private delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [StructLayout(LayoutKind.Sequential)]
    public struct RECT
    {
        public int Left;
        public int Top;
        public int Right;
        public int Bottom;
    }

    [DllImport("user32.dll")]
    public static extern bool GetWindowRect(IntPtr hWnd, out RECT rect);

    [DllImport("user32.dll")]
    public static extern uint GetDpiForWindow(IntPtr hWnd);

    [DllImport("user32.dll")]
    public static extern bool PrintWindow(IntPtr hWnd, IntPtr hdcBlt, uint flags);

    [DllImport("user32.dll")]
    private static extern bool EnumWindows(EnumWindowsProc callback, IntPtr lParam);

    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint processId);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetClassName(IntPtr hWnd, System.Text.StringBuilder className, int maxCount);

    [DllImport("user32.dll")]
    private static extern bool IsWindowVisible(IntPtr hWnd);

    [DllImport("user32.dll")]
    public static extern bool PostMessage(IntPtr hWnd, uint message, IntPtr wParam, IntPtr lParam);

    [DllImport("user32.dll")]
    public static extern IntPtr SendMessage(IntPtr hWnd, uint message, IntPtr wParam, IntPtr lParam);

    public static IntPtr FindPiWebWindow(uint processId)
    {
        IntPtr found = IntPtr.Zero;
        EnumWindows(delegate (IntPtr hWnd, IntPtr lParam)
        {
            uint candidateProcessId;
            GetWindowThreadProcessId(hWnd, out candidateProcessId);
            if (processId != 0 && candidateProcessId != processId)
                return true;
            if (!IsWindowVisible(hWnd))
                return true;
            var className = new System.Text.StringBuilder(128);
            GetClassName(hWnd, className, className.Capacity);
            if (className.ToString() != "PiWebLauncherModernWindow_v2")
                return true;
            found = hWnd;
            return false;
        }, IntPtr.Zero);
        return found;
    }
}
"@
}

$executable = if ($Packaged) {
    Join-Path $projectRoot "dist\PiWeb.exe"
}
else {
    Join-Path $projectRoot ".venv-build\Scripts\pythonw.exe"
}
$arguments = if ($Packaged) {
    @()
}
else {
    @(Join-Path $projectRoot "launcher.py")
}
if (-not (Test-Path -LiteralPath $executable)) {
    throw "Preview executable was not found: $executable"
}

$oldPythonPath = $env:PYTHONPATH
$oldPreview = $env:PIWEB_LAUNCHER_UI_PREVIEW
$oldPreviewSeconds = $env:PIWEB_LAUNCHER_UI_PREVIEW_SECONDS
$oldPreviewState = $env:PIWEB_LAUNCHER_UI_PREVIEW_STATE
$oldPreviewAutoUpdate = $env:PIWEB_LAUNCHER_UI_PREVIEW_AUTO_UPDATE
$process = $null
try {
    $env:PYTHONPATH = Join-Path $projectRoot "src"
    $env:PIWEB_LAUNCHER_UI_PREVIEW = "1"
    $env:PIWEB_LAUNCHER_UI_PREVIEW_SECONDS = "10"
    $env:PIWEB_LAUNCHER_UI_PREVIEW_STATE = $State
    $env:PIWEB_LAUNCHER_UI_PREVIEW_AUTO_UPDATE = if ($AutoUpdateOff) { "0" } else { "1" }
    $startParameters = @{
        FilePath = $executable
        WorkingDirectory = $projectRoot
        WindowStyle = "Normal"
        PassThru = $true
    }
    if ($arguments.Count -gt 0) {
        $startParameters.ArgumentList = $arguments
    }
    $process = Start-Process @startParameters

    $deadline = [DateTime]::UtcNow.AddSeconds(5)
    $handle = [IntPtr]::Zero
    while ([DateTime]::UtcNow -lt $deadline) {
        Start-Sleep -Milliseconds 100
        $process.Refresh()
        # A normal launcher may already be open while previews are captured.
        # The source preview owns its window directly, so select that process
        # instead of accidentally capturing an unrelated PiWeb instance.
        $previewProcessId = [uint32]$process.Id
        $handle = [PiWebCaptureNative]::FindPiWebWindow($previewProcessId)
        if ($handle -eq [IntPtr]::Zero) {
            # Python launchers and PyInstaller one-file executables can hand
            # execution to a child process. Prefer the newest matching window
            # instead of an older launcher that the user already has open.
            $processName = if ($Packaged) { 'PiWeb' } else { 'pythonw' }
            $pythonWindows = Get-Process -Name $processName -ErrorAction SilentlyContinue |
                Where-Object { $_.MainWindowHandle -ne [IntPtr]::Zero } |
                Sort-Object StartTime -Descending
            foreach ($candidate in $pythonWindows) {
                $handle = [PiWebCaptureNative]::FindPiWebWindow(
                    [uint32]$candidate.Id
                )
                if ($handle -ne [IntPtr]::Zero) {
                    break
                }
            }
        }
        if ($handle -ne [IntPtr]::Zero) {
            break
        }
    }
    if ($handle -eq [IntPtr]::Zero) {
        throw "PiWeb preview window did not appear"
    }
    Start-Sleep -Milliseconds 1100

    $rect = New-Object PiWebCaptureNative+RECT
    if (-not [PiWebCaptureNative]::GetWindowRect($handle, [ref]$rect)) {
        throw "Could not read the PiWeb preview bounds"
    }
    $width = $rect.Right - $rect.Left
    $height = $rect.Bottom - $rect.Top
    $windowDpi = [PiWebCaptureNative]::GetDpiForWindow($handle)
    if ($windowDpi -gt 96) {
        # GetWindowRect is DPI-virtualized for this PowerShell host while
        # PrintWindow paints physical pixels. Allocate the physical surface.
        $width = [int][Math]::Ceiling($width * $windowDpi / 96.0)
        $height = [int][Math]::Ceiling($height * $windowDpi / 96.0)
    }
    $bitmap = New-Object System.Drawing.Bitmap($width, $height)
    $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
    try {
        $hdc = $graphics.GetHdc()
        try {
            if (-not [PiWebCaptureNative]::PrintWindow($handle, $hdc, 0)) {
                throw "PrintWindow failed"
            }
        }
        finally {
            $graphics.ReleaseHdc($hdc)
        }
        $bitmap.Save($OutputPath, [System.Drawing.Imaging.ImageFormat]::Png)
        if ($IconOutputPath) {
            $iconDirectory = Split-Path -Parent $IconOutputPath
            New-Item -ItemType Directory -Path $iconDirectory -Force | Out-Null
            $iconHandle = [PiWebCaptureNative]::SendMessage(
                $handle,
                0x007F,
                [IntPtr]1,
                [IntPtr]::Zero
            )
            if ($iconHandle -eq [IntPtr]::Zero) {
                throw "PiWeb window did not expose its executable icon"
            }
            $icon = [System.Drawing.Icon]::FromHandle($iconHandle)
            $iconBitmap = $icon.ToBitmap()
            try {
                $iconBitmap.Save(
                    $IconOutputPath,
                    [System.Drawing.Imaging.ImageFormat]::Png
                )
            }
            finally {
                $iconBitmap.Dispose()
            }
        }
    }
    finally {
        $graphics.Dispose()
        $bitmap.Dispose()
    }
    Write-Output (Resolve-Path -LiteralPath $OutputPath).Path
    if ($IconOutputPath) {
        Write-Output (Resolve-Path -LiteralPath $IconOutputPath).Path
    }
}
finally {
    if ($handle -and $handle -ne [IntPtr]::Zero) {
        [void][PiWebCaptureNative]::PostMessage(
            $handle,
            0x0010,
            [IntPtr]::Zero,
            [IntPtr]::Zero
        )
    }
    if ($process -and -not $process.HasExited) {
        [void]$process.CloseMainWindow()
        if (-not $process.WaitForExit(2000)) {
            Stop-Process -Id $process.Id
        }
    }
    $env:PYTHONPATH = $oldPythonPath
    $env:PIWEB_LAUNCHER_UI_PREVIEW = $oldPreview
    $env:PIWEB_LAUNCHER_UI_PREVIEW_SECONDS = $oldPreviewSeconds
    $env:PIWEB_LAUNCHER_UI_PREVIEW_STATE = $oldPreviewState
    $env:PIWEB_LAUNCHER_UI_PREVIEW_AUTO_UPDATE = $oldPreviewAutoUpdate
}
