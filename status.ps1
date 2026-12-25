[System.Net.WebRequest]::DefaultWebProxy = New-Object System.Net.WebProxy
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$cfg = Get-Content (Join-Path $Root "config.json") -Raw -Encoding UTF8 | ConvertFrom-Json
$Port = [int]$cfg.bind_port
$HostIp = [string]$cfg.bind_host

try {
    $resp = Invoke-RestMethod -Uri "http://${HostIp}:${Port}/health" -TimeoutSec 2
    Write-Output "[HEALTH] $($resp | ConvertTo-Json -Compress)"
} catch {
    Write-Output "[HEALTH] Offline"
}

$TunnelMode = ""
if ($null -ne $cfg.tunnel_mode) {
    $TunnelMode = ([string]$cfg.tunnel_mode).Trim().ToLower()
}
if (-not $TunnelMode) {
    $cfTok = [string]$cfg.cloudflare_tunnel_token
    $pubUrl = [string]$cfg.public_url
    if ($cfTok -and $cfTok.Trim().Length -gt 10) {
        $TunnelMode = "cf_token"
    } elseif ($pubUrl -and $pubUrl.Trim().Length -gt 0) {
        $TunnelMode = "custom_external"
    } else {
        $TunnelMode = "unconfigured"
    }
}
Write-Output "[TUNNEL] mode=$TunnelMode public_url=$($cfg.public_url)"

Get-CimInstance Win32_Process | Where-Object {
    ($_.Name -match "python" -and $_.CommandLine -like "*WinControl_MCP*" -and $_.CommandLine -match "(server|tray_app)\.py") -or
    ($_.Name -eq "cloudflared.exe" -and ($_.CommandLine -like "*WinControl_MCP*" -or $_.CommandLine -like "*cloudflared_quick.log*"))
} | Select-Object ProcessId, Name, CommandLine | Format-Table -AutoSize
