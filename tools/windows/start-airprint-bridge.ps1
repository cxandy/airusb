# AirUSB AirPrint bridge (Windows): share the USB/IP printer with iPhone/iPad.
# Run from an elevated PowerShell ("Run as Administrator").
param(
    [string]$Printer = "Brother MFC-7420",
    [string]$ShareName = "AirUSB",
    [int]$Port = 631,
    [switch]$NoShare
)

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$bridge = Join-Path $here "airprint-bridge.py"

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run this script as Administrator (right-click PowerShell -> Run as administrator)."
}

if (-not (Get-Printer -Name $Printer -ErrorAction SilentlyContinue)) {
    throw "Printer '$Printer' not found. Attach the board first with install-and-attach.ps1."
}

# Home LAN: Windows blocks sharing on 'Public' networks.
$profile = Get-NetConnectionProfile | Where-Object { $_.IPv4Connectivity -ne 'NoTraffic' } | Select-Object -First 1
if ($profile -and $profile.NetworkCategory -eq 'Public') {
    Write-Host "Switching network '$($profile.InterfaceAlias)' from Public to Private ..."
    Set-NetConnectionProfile -InterfaceIndex $profile.InterfaceIndex -NetworkCategory Private
}

if (-not $NoShare) {
    Write-Host "Sharing '$Printer' as \\$env:COMPUTERNAME\$ShareName ..."
    Set-Printer -Name $Printer -Shared $true -ShareName $ShareName
}

$ruleName = "AirUSB AirPrint (IPP $Port)"
if (-not (Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -DisplayName $ruleName -Direction Inbound -Protocol TCP `
        -LocalPort $Port -Action Allow -Profile Private | Out-Null
}
Write-Host "Firewall allows inbound TCP $Port on Private networks."

Write-Host "Checking Python dependencies ..."
python -m pip install --quiet -r (Join-Path $here "requirements-airprint.txt")

# Run the bridge as a logon scheduled task so it survives reboots and shell exits.
$taskName = "AirUSB AirPrint Bridge"
$py = (Get-Command python.exe).Source
$action = New-ScheduledTaskAction -Execute $py `
    -Argument "-u `"$bridge`" --printer `"$Printer`" --port $Port" `
    -WorkingDirectory $here
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Settings $settings -RunLevel Highest -Force | Out-Null
Start-ScheduledTask -TaskName $taskName

Start-Sleep -Seconds 2
Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
    Select-Object LocalAddress, LocalPort, State
Write-Host "`niPhone: open Settings -> Wi-Fi (same LAN), then in an app tap Share -> Print."
Write-Host "Look for 'AirUSB Brother MFC-7420' in the printer list."
Write-Host "Task: $taskName (starts automatically at logon)"
