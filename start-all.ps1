$ErrorActionPreference = "Stop"
[System.Net.WebRequest]::DefaultWebProxy = New-Object System.Net.WebProxy
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$CfgPath = Join-Path $Root "config.json"
$LogDir = Join-Path $Root ".logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

function Start-DetachedHidden {
    param(
        [string]$CommandLine,
        [string]$WorkDir
    )
    $si = New-CimInstance -ClassName Win32_ProcessStartup -Property @{ ShowWindow = [uint16]0 } -ClientOnly
    $res = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
        CommandLine = $CommandLine
        CurrentDirectory = $WorkDir
        ProcessStartupInformation = $si
    }
    if ($res.ReturnValue -ne 0) {
        throw "Failed to launch detached process (rc=$($res.ReturnValue)): $CommandLine"
    }
    return $res.ProcessId
}

$cfg = Get-Content $CfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
$Port = [int]$cfg.bind_port
$HostIp = [string]$cfg.bind_host

# 1. Start WinControl_MCP if not already listening
$listening = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if (-not $listening) {
    $PyW = Join-Path $Root ".venv\Scripts\pythonw.exe"
    if (-not (Test-Path $PyW)) {
        $PyW = Join-Path $Root ".venv\Scripts\python.exe"
    }
    $ServerPy = Join-Path $Root "server.py"
    $null = Start-DetachedHidden -CommandLine "`"$PyW`" `"$ServerPy`"" -WorkDir $Root
    Start-Sleep -Seconds 2
}

# Verify health
$healthy = $false
for ($i = 0; $i -lt 10; $i++) {
    try {
        $resp = Invoke-RestMethod -Uri "http://${HostIp}:${Port}/health" -TimeoutSec 2
        if ($resp.status -eq "ok") {
            $healthy = $true
            break
        }
    } catch {
        Start-Sleep -Milliseconds 500
    }
}

if ($healthy) {
    Write-Output "[OK] WinControl_MCP listening on http://${HostIp}:${Port}"
} else {
    Write-Error "[FAIL] WinControl_MCP failed health check on port $Port"
    exit 1
}

function Wait-TunnelDnsReady {
    param([int]$MaxWaitSec = 90)
    $deadline = (Get-Date).AddSeconds($MaxWaitSec)
    $delay = 2
    while ((Get-Date) -lt $deadline) {
        try {
            $srv = Resolve-DnsName -Name "_v2-origintunneld._tcp.argotunnel.com" -Type SRV -DnsOnly -ErrorAction Stop
            if ($srv) {
                return $true
            }
        } catch {
        }
        Start-Sleep -Seconds $delay
        if ($delay -lt 5) { $delay += 1 }
    }
    return $false
}

# 2. Start cloudflared if token is configured
$CfToken = [string]$cfg.cloudflare_tunnel_token
$CfExe = Join-Path $Root "bin\cloudflared.exe"
if ($CfToken -and $CfToken.Trim().Length -gt 10 -and (Test-Path $CfExe)) {
    $existingCf = Get-CimInstance Win32_Process -Filter "Name = 'cloudflared.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like "*WinControl_MCP*" -or $_.CommandLine -like "*$CfToken*" }
    if (-not $existingCf) {
        $CfLog = Join-Path $LogDir "cloudflared.log"
        if ((Test-Path $CfLog) -and ((Get-Item $CfLog).Length -gt 5MB)) {
            Move-Item -Path $CfLog -Destination ($CfLog + ".1") -Force -ErrorAction SilentlyContinue
        }
        $cfCmd = "`"$CfExe`" tunnel --no-autoupdate --logfile `"$CfLog`" run --protocol http2 --token $($CfToken.Trim())"
        $startedPid = $null
        for ($attempt = 1; $attempt -le 5; $attempt++) {
            $dnsTimeout = if ($attempt -eq 1) { 90 } else { 15 }
            $dnsOk = Wait-TunnelDnsReady -MaxWaitSec $dnsTimeout
            if (-not $dnsOk) {
                Write-Output "[WARN] DNS lookup for _v2-origintunneld._tcp.argotunnel.com timed out (attempt $attempt/5); retrying..."
                Start-Sleep -Seconds (5 * $attempt)
                continue
            }
            $cfPid = Start-DetachedHidden -CommandLine $cfCmd -WorkDir $Root
            Start-Sleep -Seconds 4
            $alive = Get-Process -Id $cfPid -ErrorAction SilentlyContinue
            if ($alive) {
                $startedPid = $cfPid
                break
            }
            Write-Output "[WARN] cloudflared exited prematurely after launch (attempt $attempt/5); retrying..."
            Start-Sleep -Seconds (5 * $attempt)
        }
        if ($startedPid) {
            Write-Output "[OK] cloudflared tunnel started detached (PID=$startedPid)"
        } else {
            Write-Output "[WARN] cloudflared failed to stay connected after 5 attempts; check .logs\cloudflared.log"
        }
    } else {
        Write-Output "[OK] cloudflared tunnel already running"
    }
} else {
    Write-Output "[INFO] cloudflare_tunnel_token not set in config.json; skipping tunnel startup."
}
