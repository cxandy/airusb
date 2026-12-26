# AirUSB Windows setup: install usbip-win2, attach the board, make the link persistent.
# Run from an elevated PowerShell ("Run as Administrator").
param(
    [string]$Server = "",
    [string]$BusId = "1-1",
    [switch]$SkipInstall
)

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$usbip = "${env:ProgramFiles}\USBip\usbip.exe"

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run this script as Administrator (right-click PowerShell -> Run as administrator)."
}

if (-not $Server) {
    . (Join-Path $here "discover-airusb.ps1")
    Write-Host "Looking for AirUSB boards on the local network ..."
    $boards = @(Find-AirUSBBoards)
    if ($boards.Count -eq 1) {
        $Server = $boards[0]
        Write-Host "Found AirUSB at $Server"
    } elseif ($boards.Count -gt 1) {
        Write-Host "Found $($boards.Count) AirUSB boards: $($boards -join ', ')"
        $Server = Read-Host "Which IP would you like to use?"
    } else {
        Write-Host "No AirUSB board found automatically. Make sure the board is on the same Wi-Fi."
        Write-Host "You can also open http://airusb-XXXXXX.local/ in a browser to see its status."
        $Server = Read-Host "AirUSB board IP or hostname"
    }
}

# Verify bundled installers against SHA256SUMS.txt
foreach ($line in Get-Content (Join-Path $here "SHA256SUMS.txt")) {
    if ($line -match '^([0-9a-f]{64})\s+(\S+)$') {
        $file = Join-Path $here $Matches[2]
        if (Test-Path $file) {
            $actual = (Get-FileHash $file -Algorithm SHA256).Hash.ToLowerInvariant()
            if ($actual -ne $Matches[1]) {
                throw "Checksum mismatch for $($Matches[2])"
            }
        }
    }
}

if (-not $SkipInstall) {
    $arch = (Get-CimInstance Win32_Processor | Select-Object -First 1).Architecture
    $installer = if ($arch -eq 12 -or $env:PROCESSOR_ARCHITECTURE -eq "ARM64") {
        "USBip-0.9.8.1-arm64.exe"
    } else {
        "USBip-0.9.8.1-x64.exe"
    }
    Write-Host "Installing $installer ..."
    $proc = Start-Process -FilePath (Join-Path $here $installer) `
        -ArgumentList "/VERYSILENT", "/NORESTART", "/SUPPRESSMSGBOXES" -Wait -PassThru
    if ($proc.ExitCode -ne 0) {
        throw "usbip-win2 installer exited with code $($proc.ExitCode)"
    }
}

if (-not (Test-Path $usbip)) {
    throw "usbip.exe not found at $usbip"
}

Write-Host "`nExported USB devices on $Server :"
& $usbip list -r $Server

Write-Host "`nAttaching $BusId ..."
& $usbip attach -r $Server -b $BusId --once

# Remember this device so it attaches automatically when the driver loads / after reboot.
& $usbip port --stash 1

Write-Host "`nImported USB devices:"
& $usbip port

Write-Host "`nPrinters (Windows should have installed the driver automatically):"
Get-Printer | Select-Object Name, DriverName, PortName, PrinterStatus | Format-Table -AutoSize
