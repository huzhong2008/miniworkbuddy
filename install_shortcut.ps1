# Create a desktop shortcut with a custom icon.
# Called by the installer .bat, or run directly with:
#   powershell -NoProfile -ExecutionPolicy Bypass -File install_shortcut.ps1
#
# NOTE: messages are ASCII on purpose. Windows PowerShell 5.1 reads .ps1 files
# as ANSI when they have no BOM, so Chinese text here would be garbled.

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$desktop = [Environment]::GetFolderPath("Desktop")
$lnk = Join-Path $desktop "TripCraft.lnk"

$startBat = Join-Path $root "start.bat"
$icon = Join-Path $root "assets\tripcraft.ico"

if (-not (Test-Path $startBat)) {
    Write-Host "[x] start.bat not found next to this script." -ForegroundColor Red
    exit 1
}

$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($lnk)
$shortcut.TargetPath = "cmd.exe"
$shortcut.Arguments = '/c "' + $startBat + '"'
$shortcut.WorkingDirectory = $root
$shortcut.Description = "TripCraft"
$shortcut.WindowStyle = 7          # 7 = minimized; the user only needs the browser
if (Test-Path $icon) {
    $shortcut.IconLocation = $icon
} else {
    Write-Host "[!] assets\tripcraft.ico not found, using default icon." -ForegroundColor Yellow
}
$shortcut.Save()

if (Test-Path $lnk) {
    Write-Host ""
    Write-Host "[OK] Desktop shortcut created: TripCraft" -ForegroundColor Green
    Write-Host "     Double-click it to start (browser opens automatically)."
    Write-Host ""
    exit 0
} else {
    Write-Host "[x] Failed to create the shortcut." -ForegroundColor Red
    exit 1
}
