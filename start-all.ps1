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

# 2. Start cloudflared if token is configured
$CfToken = [string]$cfg.cloudflare_tunnel_token
$CfExe = Join-Path $Root "bin\cloudflared.exe"
if ($CfToken -and $CfToken.Trim().Length -gt 10 -and (Test-Path $CfExe)) {
    $existingCf = Get-CimInstance Win32_Process -Filter "Name = 'cloudflared.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like "*WinControl_MCP*" -or $_.CommandLine -like "*$CfToken*" }
    if (-not $existingCf) {
        $CfLog = Join-Path $LogDir "cloudflared.log"
        $cfCmd = "`"$CfExe`" tunnel --no-autoupdate --logfile `"$CfLog`" run --protocol http2 --token $($CfToken.Trim())"
        $cfPid = Start-DetachedHidden -CommandLine $cfCmd -WorkDir $Root
        Write-Output "[OK] cloudflared tunnel started detached (PID=$cfPid)"
    } else {
        Write-Output "[OK] cloudflared tunnel already running"
    }
} else {
    Write-Output "[INFO] cloudflare_tunnel_token not set in config.json; skipping tunnel startup."
}
