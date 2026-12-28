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

    # Use the real prefix length when it is /24../30, otherwise fall back to /24
    # around the local address, and cap the scan at 254 hosts.
    $prefix = if ($local.PrefixLength -ge 24 -and $local.PrefixLength -le 30) { [int]$local.PrefixLength } else { 24 }
    $octets = $local.IPAddress.Split('.') | ForEach-Object { [uint32]$_ }
    $ipNum = ($octets[0] -shl 24) -bor ($octets[1] -shl 16) -bor ($octets[2] -shl 8) -bor $octets[3]
    $count = [uint32]([math]::Pow(2, 32 - $prefix))
    $start = [uint32]([math]::Floor($ipNum / $count) * $count)

    $pending = New-Object 'System.Collections.Generic.List[object]'
    for ($i = 1; $i -lt $count - 1; $i++) {
        $n = [uint32]($start + $i)
        if ($n -eq $ipNum) { continue }
        $ip = "{0}.{1}.{2}.{3}" -f (($n -shr 24) -band 0xFF), (($n -shr 16) -band 0xFF), (($n -shr 8) -band 0xFF), ($n -band 0xFF)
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
