# Discover AirUSB boards on the local network by finding hosts listening on
# USB/IP port 3240. Pure .NET/PowerShell: no Python, Bonjour or mDNS required.

function Find-AirUSBBoards([int]$WaitMs = 1200) {
    $iface = (Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
        Sort-Object RouteMetric | Select-Object -First 1).InterfaceIndex
    if (-not $iface) { return @() }
    $local = Get-NetIPAddress -AddressFamily IPv4 -InterfaceIndex $iface -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' } |
        Select-Object -First 1
    if (-not $local) { return @() }

    $prefix = ($local.IPAddress -split '\.')[0..2] -join '.'
    $pending = New-Object 'System.Collections.Generic.List[object]'
    foreach ($n in 1..254) {
        $ip = "$prefix.$n"
        if ($ip -eq $local.IPAddress) { continue }
        $client = New-Object System.Net.Sockets.TcpClient
        try {
            $async = $client.BeginConnect($ip, 3240, $null, $null)
            $pending.Add([pscustomobject]@{ IP = $ip; Client = $client; Async = $async })
        } catch {
            $client.Close()
        }
    }
    Start-Sleep -Milliseconds $WaitMs
    $found = New-Object 'System.Collections.Generic.List[string]'
    foreach ($item in $pending) {
        try {
            if ($item.Async.AsyncWaitHandle.WaitOne(0) -and $item.Client.Connected) {
                $found.Add($item.IP)
            }
        } catch {}
        $item.Client.Close()
    }
    return $found.ToArray()
}
