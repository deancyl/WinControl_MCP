$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$VbsPath = Join-Path $Root "launch-silent.vbs"
$TaskName = "WinControl_MCP_Autostart"

$Action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$VbsPath`""
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 0)

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null
Write-Output "[OK] Registered logon scheduled task: $TaskName -> $VbsPath"
