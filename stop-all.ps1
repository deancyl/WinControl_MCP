param([switch]$IncludeTray)

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path

$procs = Get-CimInstance Win32_Process | Where-Object {
    ($_.Name -match "python" -and $_.CommandLine -like "*WinControl_MCP*" -and $_.CommandLine -match "(?<![a-zA-Z0-9_])server\.py") -or
    ($IncludeTray -and $_.Name -match "python" -and $_.CommandLine -like "*WinControl_MCP*" -and $_.CommandLine -match "(?<![a-zA-Z0-9_])tray_app\.py") -or
    ($_.Name -eq "cloudflared.exe" -and $_.CommandLine -like "*WinControl_MCP*")
}

if (-not $procs) {
    Write-Output "[INFO] No WinControl_MCP or cloudflared processes found."
} else {
    foreach ($p in $procs) {
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
        Write-Output "[OK] Stopped PID $($p.ProcessId) ($($p.Name))"
    }
}
