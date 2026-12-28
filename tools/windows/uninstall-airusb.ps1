# AirUSB Windows restore: remove the AirPrint task, USB/IP attach/stash,
# firewall rule, AirUSB printer share and the AirUSB RAW 9100 network queue.
# Run from an elevated PowerShell. The printer's Windows driver and the
# usbip-win2 driver are kept unless -RemoveDriver is passed.
param(
    [switch]$RemoveDriver
)

$ErrorActionPreference = "Continue"
$usbip = "${env:ProgramFiles}\USBip\usbip.exe"
$uninstaller = "${env:ProgramFiles}\USBip\unins000.exe"
$taskName = "AirUSB AirPrint Bridge"
$ruleName = "AirUSB AirPrint (IPP 631)"

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run this script as Administrator (right-click PowerShell -> Run as administrator)."
}

Write-Host "[1/4] Stopping and removing the AirPrint bridge task ..."
& schtasks /End /TN $taskName 2>$null | Out-Null
& schtasks /Delete /TN $taskName /F 2>$null | Out-Null

Write-Host "[2/4] Detaching USB/IP devices and clearing automatic re-attach ..."
if (Test-Path $usbip) {
    $ports = @()
    & $usbip port 2>$null | ForEach-Object {
        if ($_ -match '^\s*Port\s+(\d+)\s*:') { $ports += [int]$Matches[1] }
    }
    foreach ($port in $ports) {
        & $usbip detach -p $port | Out-Host
    }
    # With nothing imported, `port --stash` stores an empty persistent list.
    & $usbip port --stash 2>$null | Out-Null
    $persistent = & $usbip list --persistent 2>$null
    if ($persistent) {
        Write-Host "  Persistent entries remain; reboot and check 'usbip list --persistent'."
    }
    Get-Process usbip -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
} else {
    Write-Host "  usbip.exe not installed, skipping."
}

Write-Host "[3/4] Removing firewall rule, AirUSB printer share and network queue ..."
& netsh advfirewall firewall delete rule "name=$ruleName" 2>$null | Out-Null
Get-Printer -ErrorAction SilentlyContinue |
    Where-Object { $_.Shared -and $_.ShareName -eq "AirUSB" } |
    ForEach-Object {
        Set-Printer -Name $_.Name -Shared $false
        Write-Host "  Unshared '$($_.Name)'"
    }
Get-Printer -ErrorAction SilentlyContinue |
    Where-Object { $_.PortName -eq "AirUSB_Board" } |
    ForEach-Object {
        Remove-Printer -Name $_.Name
        Write-Host "  Removed network queue '$($_.Name)'"
    }
if (-not (Get-Printer -ErrorAction SilentlyContinue | Where-Object { $_.PortName -eq "AirUSB_Board" })) {
    if (Get-PrinterPort -Name "AirUSB_Board" -ErrorAction SilentlyContinue) {
        Remove-PrinterPort -Name "AirUSB_Board"
        Write-Host "  Removed printer port 'AirUSB_Board'"
    }
}

Write-Host "[4/4] USB/IP driver ..."
if ($RemoveDriver) {
    if (Test-Path $uninstaller) {
        Start-Process -FilePath $uninstaller -ArgumentList "/VERYSILENT", "/NORESTART", "/SUPPRESSMSGBOXES" -Wait
        Write-Host "  usbip-win2 uninstalled (a reboot may be required)."
    } else {
        Write-Host "  usbip-win2 uninstaller not found, skipping."
    }
} else {
    Write-Host "  usbip-win2 driver kept (remove it from Windows Installed apps or rerun with -RemoveDriver)."
}

Write-Host "`nDone: PC-side AirUSB integration has been removed."
