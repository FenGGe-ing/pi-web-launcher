<#
.SYNOPSIS
Check a native capture and composite its original corner pixels on light and dark backgrounds.
.EXAMPLE
.\tools\check_ui_corners.ps1 -Path .\artifacts\custom.png -Radius 9.5 -OutputPath .\artifacts\edges.png
.NOTES
Use the physical Radius reported by capture_ui_preview.ps1 -Verbose.
The top row uses a light background, the bottom row a dark one. In each row
the original patches are ordered top left, top right, bottom left, bottom right.
Inspect the output for halos. The input image is never modified.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Path,
    [Parameter(Mandatory)][ValidateRange(0, 192)][double]$Radius,
    [Parameter(Mandatory)][string]$OutputPath
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
$source = (Get-Item -LiteralPath $Path).FullName
$dest = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputPath)
if ($dest -eq $source -or [IO.Path]::GetExtension($dest) -ne '.png') {
    throw 'Choose a separate PNG for the corner comparison.'
}
$image = [Drawing.Bitmap]::FromFile($source)
$size = [Math]::Max(48, [int][Math]::Ceiling($Radius) + 8)
$sheet = [Drawing.Bitmap]::new(4 * $size, 2 * $size)
$canvas = [Drawing.Graphics]::FromImage($sheet)
try {
    if ($image.PixelFormat -ne 'Format32bppArgb' -or $image.Width -lt 2 * $size -or $image.Height -lt 2 * $size) {
        throw 'Expected a full RGBA window capture.'
    }
    if ($image.GetPixel(($image.Width / 2), ($image.Height / 2)).A -ne 255) {
        throw 'Transparent content in the middle of the window.'
    }
    $canvas.Clear([Drawing.Color]::FromArgb(247, 249, 253))
    $dark = [Drawing.SolidBrush]::new([Drawing.Color]::FromArgb(16, 20, 32))
    try { $canvas.FillRectangle($dark, 0, $size, $sheet.Width, $size) } finally { $dark.Dispose() }
    $fractional = 0
    for ($corner = 0; $corner -lt 4; $corner++) {
        $left = if ($corner % 2) { $image.Width - $size } else { 0 }
        $top = if ($corner -gt 1) { $image.Height - $size } else { 0 }
        $crop = [Drawing.Rectangle]::new($left, $top, $size, $size)
        foreach ($row in (0, 1)) {
            $cell = [Drawing.Rectangle]::new(($corner * $size), ($row * $size), $size, $size)
            $canvas.DrawImage($image, $cell, $crop, [Drawing.GraphicsUnit]::Pixel)
        }
        $before = $fractional
        for ($y = 0; $y -le $Radius; $y++) {
            for ($x = 0; $x -le $Radius; $x++) {
                $px = if ($left) { $image.Width - 1 - $x } else { $x }
                $py = if ($top) { $image.Height - 1 - $y } else { $y }
                $alpha = $image.GetPixel($px, $py).A
                # Only pixels crossed by the arc may have fractional coverage.
                $dx = $Radius - $x
                $dy = $Radius - $y
                $nearX = [Math]::Max(0.0, $dx - 1)
                $nearY = [Math]::Max(0.0, $dy - 1)
                if (($dx*$dx + $dy*$dy -le $Radius*$Radius -and $alpha -ne 255) -or
                    ($Radius -gt 0 -and $nearX*$nearX + $nearY*$nearY -ge $Radius*$Radius -and $alpha -ne 0)) {
                    throw "Unexpected alpha $alpha at ($px, $py) for radius $Radius."
                }
                if ($alpha -gt 0 -and $alpha -lt 255) { $fractional++ }
            }
        }
        if ($Radius -and $fractional -eq $before) { throw "Corner $corner is not antialiased." }
    }
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($dest))
    $sheet.Save($dest, [Drawing.Imaging.ImageFormat]::Png)
    [pscustomobject]@{ Width=$image.Width; Height=$image.Height; Radius=$Radius; FractionalPixels=$fractional; Sheet=$dest }
} finally {
    $canvas.Dispose()
    $sheet.Dispose()
    $image.Dispose()
}
