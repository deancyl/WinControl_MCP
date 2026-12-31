param(
    [switch]$Minimized,
    [switch]$KeepExisting
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$PyW = Join-Path $Root ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $PyW)) {
    $PyW = Join-Path $Root ".venv\Scripts\python.exe"
}
$TrayPy = Join-Path $Root "tray_app.py"

function Get-TrayProcesses {
    return @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
        Where-Object {
            $_.Name -match '^python' -and ([string]$_.CommandLine -like '*tray_app.py*')
        })
}

$existing = Get-TrayProcesses
if ($KeepExisting -and $existing.Count -gt 0) {
    $pids = ($existing | ForEach-Object { $_.ProcessId }) -join ","
    Write-Output "[OK] tray_app.py already running (PID=$pids)"
    exit 0
}

if ($existing.Count -gt 0) {
    foreach ($p in $existing) {
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    }
    $deadline = (Get-Date).AddSeconds(3)
    while ((Get-Date) -lt $deadline) {
        $left = Get-TrayProcesses
        if ($left.Count -eq 0) { break }
        Start-Sleep -Milliseconds 150
    }
}

$cmd = "`"$PyW`" `"$TrayPy`""
if ($Minimized) {
    $cmd = "$cmd --minimized"
}
$showWindow = if ($Minimized) { [uint16]0 } else { [uint16]1 }
$si = New-CimInstance -ClassName Win32_ProcessStartup -Property @{ ShowWindow = $showWindow } -ClientOnly
$res = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
    CommandLine = $cmd
    CurrentDirectory = $Root
    ProcessStartupInformation = $si
}
if ($res.ReturnValue -ne 0) {
    Write-Error "[FAIL] Win32_Process.Create failed (rc=$($res.ReturnValue)): $cmd"
    exit 1
}

Start-Sleep -Milliseconds 1500
$alive = Get-TrayProcesses
if ($alive.Count -gt 0) {
    $pids = ($alive | ForEach-Object { $_.ProcessId }) -join ","
    Write-Output "[OK] tray_app.py started detached via WMI (launch_pid=$($res.ProcessId), alive_pids=$pids)"
    exit 0
}

Write-Error "[FAIL] tray_app.py exited prematurely after WMI launch (launch_pid=$($res.ProcessId)); check .logs\tray.log / .logs\tray_crash.log"
exit 1
