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

# 2. Resolve tunnel_mode (with zero-regression legacy inference)
$CfToken = [string]$cfg.cloudflare_tunnel_token
$PublicUrl = [string]$cfg.public_url
$TunnelMode = ""
if ($null -ne $cfg.tunnel_mode) {
    $TunnelMode = ([string]$cfg.tunnel_mode).Trim().ToLower()
}
if (-not $TunnelMode) {
    if ($CfToken -and $CfToken.Trim().Length -gt 10) {
        $TunnelMode = "cf_token"
    } elseif ($PublicUrl -and $PublicUrl.Trim().Length -gt 0) {
        $TunnelMode = "custom_external"
    } else {
        $TunnelMode = "unconfigured"
    }
}

$CfExe = Join-Path $Root "bin\cloudflared.exe"
$CfLog = Join-Path $LogDir "cloudflared.log"

function Start-CloudflaredWithRetry {
    param(
        [string]$CommandLine,
        [string]$Label
    )
    if ((Test-Path $CfLog) -and ((Get-Item $CfLog).Length -gt 5MB)) {
        Move-Item -Path $CfLog -Destination ($CfLog + ".1") -Force -ErrorAction SilentlyContinue
    }
    $startedPid = $null
    for ($attempt = 1; $attempt -le 5; $attempt++) {
        $dnsTimeout = if ($attempt -eq 1) { 90 } else { 15 }
        $dnsOk = Wait-TunnelDnsReady -MaxWaitSec $dnsTimeout
        if (-not $dnsOk) {
            Write-Output "[WARN] DNS lookup for _v2-origintunneld._tcp.argotunnel.com timed out (attempt $attempt/5); retrying..."
            Start-Sleep -Seconds (5 * $attempt)
            continue
        }
        $cfPid = Start-DetachedHidden -CommandLine $CommandLine -WorkDir $Root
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
        Write-Output "[OK] $Label started detached (PID=$startedPid)"
    } else {
        Write-Output "[WARN] $Label failed to stay connected after 5 attempts; check .logs\cloudflared.log"
    }
}

function Find-ExistingNamedCloudflared {
    param([string]$ExtraMatch = "")
    return Get-CimInstance Win32_Process -Filter "Name = 'cloudflared.exe'" -ErrorAction SilentlyContinue |
        Where-Object {
            $cl = [string]$_.CommandLine
            $isQuick = ($cl -like "*cloudflared_quick.log*") -or ($cl -match "(?i)\s--url(\s|=)")
            if ($isQuick) { return $false }
            ($cl -like "*WinControl_MCP*") -or ($ExtraMatch -and $cl -like "*$ExtraMatch*")
        }
}

switch ($TunnelMode) {
    "cf_token" {
        if ($CfToken -and $CfToken.Trim().Length -gt 10 -and (Test-Path $CfExe)) {
            $existingCf = Find-ExistingNamedCloudflared -ExtraMatch $CfToken.Trim()
            if (-not $existingCf) {
                $cfCmd = "`"$CfExe`" tunnel --no-autoupdate --logfile `"$CfLog`" run --protocol http2 --token $($CfToken.Trim())"
                Start-CloudflaredWithRetry -CommandLine $cfCmd -Label "cloudflared token tunnel"
            } else {
                Write-Output "[OK] cloudflared tunnel already running"
            }
        } else {
            Write-Output "[INFO] tunnel_mode=cf_token but token or cloudflared.exe missing; skipping tunnel startup."
        }
    }
    "cf_named_local" {
        $metaCfgPath = ""
        $metaTunnelId = ""
        if ($null -ne $cfg.tunnel_meta) {
            if ($null -ne $cfg.tunnel_meta.cf_config_path) {
                $metaCfgPath = ([string]$cfg.tunnel_meta.cf_config_path).Trim()
            } elseif ($null -ne $cfg.tunnel_meta.config_path) {
                $metaCfgPath = ([string]$cfg.tunnel_meta.config_path).Trim()
            }
            if ($null -ne $cfg.tunnel_meta.cf_tunnel_id) {
                $metaTunnelId = ([string]$cfg.tunnel_meta.cf_tunnel_id).Trim()
            } elseif ($null -ne $cfg.tunnel_meta.tunnel_id) {
                $metaTunnelId = ([string]$cfg.tunnel_meta.tunnel_id).Trim()
            }
        }
        if (-not $metaCfgPath) {
            $metaCfgPath = Join-Path $Root ".runtime\cf\config.yml"
        }
        if ((Test-Path $metaCfgPath) -and (Test-Path $CfExe)) {
            $existingCf = Find-ExistingNamedCloudflared -ExtraMatch $metaCfgPath
            if (-not $existingCf) {
                $cfCmd = "`"$CfExe`" tunnel --no-autoupdate --logfile `"$CfLog`" --config `"$metaCfgPath`" run --protocol http2"
                if ($metaTunnelId) {
                    $cfCmd = "$cfCmd $metaTunnelId"
                }
                Start-CloudflaredWithRetry -CommandLine $cfCmd -Label "cloudflared local named tunnel"
            } else {
                Write-Output "[OK] cloudflared local named tunnel already running"
            }
        } else {
            Write-Output "[WARN] tunnel_mode=cf_named_local but config.yml ($metaCfgPath) or cloudflared.exe missing; skipping."
        }
    }
    "tailscale_funnel" {
        $tsExe = (Get-Command tailscale -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source)
        if (-not $tsExe) {
            $cand = "C:\Program Files\Tailscale\tailscale.exe"
            if (Test-Path $cand) { $tsExe = $cand }
        }
        if (-not $tsExe) {
            Write-Output "[WARN] tunnel_mode=tailscale_funnel but tailscale.exe not found; skipping."
        } else {
            try {
                $tsStatusRaw = & $tsExe status --json 2>$null
                $tsStatus = $tsStatusRaw | ConvertFrom-Json
                if ($tsStatus.BackendState -ne "Running") {
                    Write-Output "[WARN] Tailscale BackendState=$($tsStatus.BackendState); please sign in via Tailscale client."
                } else {
                    $tsFunnelRaw = & $tsExe funnel status --json 2>$null
                    $exposed = $false
                    if ($tsFunnelRaw) {
                        $tsFunnel = $tsFunnelRaw | ConvertFrom-Json
                        if ($tsFunnel.AllowFunnel -and $tsFunnel.Web) {
                            foreach ($prop in $tsFunnel.AllowFunnel.PSObject.Properties) {
                                if ($prop.Value -eq $true) {
                                    $webNode = $tsFunnel.Web.($prop.Name)
                                    if ($webNode -and $webNode.Handlers -and $webNode.Handlers.'/') {
                                        $proxy = [string]$webNode.Handlers.'/'.Proxy
                                        if ($proxy -match ":$Port(/|$)") {
                                            $exposed = $true
                                            break
                                        }
                                    }
                                }
                            }
                        }
                    }
                    if ($exposed) {
                        Write-Output "[OK] Tailscale Funnel already active for port $Port"
                    } else {
                        & $tsExe funnel --bg --yes $Port 2>&1 | Out-Null
                        if ($LASTEXITCODE -eq 0) {
                            Write-Output "[OK] Tailscale Funnel ensured for port $Port"
                        } else {
                            Write-Output "[WARN] Tailscale Funnel check/enable returned exit=$LASTEXITCODE; open WinControl GUI to complete setup."
                        }
                    }
                }
            } catch {
                Write-Output "[WARN] Tailscale Funnel check failed: $($_.Exception.Message)"
            }
        }
    }
    "cf_quick" {
        Write-Output "[INFO] tunnel_mode=cf_quick; skipping auto-start on boot (ephemeral URL rotates on restart). Start from GUI."
    }
    default {
        Write-Output "[INFO] tunnel_mode=$TunnelMode; skipping local tunnel startup."
    }
}
