# Create a desktop shortcut for TripCraft.
# Called by the installer .bat, or run directly with:
#   powershell -NoProfile -ExecutionPolicy Bypass -File install_shortcut.ps1
#
# The shortcut points straight at pythonw.exe (the console-less interpreter),
# NOT at cmd.exe + start.bat. That way double-clicking the icon shows no
# console window at all -- not even a brief flash.
#
# NOTE: messages are ASCII on purpose. Windows PowerShell 5.1 reads .ps1 files
# as ANSI when they have no BOM, so Chinese text here would be garbled.

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$desktop = [Environment]::GetFolderPath("Desktop")
$lnk = Join-Path $desktop "TripCraft.lnk"

$launcher = Join-Path $root "launcher.pyw"
$icon = Join-Path $root "assets\tripcraft.ico"

if (-not (Test-Path $launcher)) {
    Write-Host "[x] launcher.pyw not found next to this script." -ForegroundColor Red
    exit 1
}

# Locate pythonw.exe: first on PATH, then next to python.exe.
$pyw = $null
$cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
if ($cmd) {
    $pyw = $cmd.Source
} else {
    $py = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($py) {
        $candidate = Join-Path (Split-Path -Parent $py.Source) "pythonw.exe"
        if (Test-Path $candidate) { $pyw = $candidate }
    }
}

if (-not $pyw) {
    Write-Host "[x] pythonw.exe not found." -ForegroundColor Red
    Write-Host "    Re-run the Python installer, choose Modify, and enable" -ForegroundColor Yellow
    Write-Host "    'Add python.exe to PATH'." -ForegroundColor Yellow
    exit 1
}

$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($lnk)
$shortcut.TargetPath = $pyw
$shortcut.Arguments = '"' + $launcher + '"'
$shortcut.WorkingDirectory = $root
$shortcut.Description = "TripCraft"
$shortcut.WindowStyle = 1          # pythonw has no window; value is irrelevant but harmless
if (Test-Path $icon) {
    $shortcut.IconLocation = $icon
} else {
    Write-Host "[!] assets\tripcraft.ico not found, using default icon." -ForegroundColor Yellow
}
$shortcut.Save()

if (Test-Path $lnk) {
    Write-Host ""
    Write-Host "[OK] Desktop shortcut created: TripCraft" -ForegroundColor Green
    Write-Host "     Target: $pyw"
    Write-Host "     Double-click it to start -- the browser opens, no console window."
    Write-Host ""
    Write-Host "     To stop the service: click the power button in the"
    Write-Host "     top-right of the web page, or use the stop script"
    Write-Host "     in the project folder."
    Write-Host ""
    exit 0
} else {
    Write-Host "[x] Failed to create the shortcut." -ForegroundColor Red
    exit 1
}
