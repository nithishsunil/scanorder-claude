# create_scan_task.ps1 - registers the weekday 7:00 AM (Pacific) scan task for scangoo_ai-v15.py in THIS folder.
$TaskName   = "scangoo_ai-v15"
$PythonExe  = "C:\Users\nithi\AppData\Local\Python\bin\python.exe"
$ScriptName = "scangoo_ai-v15.py"
$WorkDir    = $PSScriptRoot
$LogFile    = Join-Path $WorkDir "scan_log.txt"

if (-not (Test-Path $PythonExe))                        { throw "Python not found: $PythonExe" }
if (-not (Test-Path (Join-Path $WorkDir $ScriptName)))  { throw "$ScriptName not found in $WorkDir" }

# PYTHONUTF8=1 keeps characters like the em dash in the AI reasons from breaking the log file
$action = New-ScheduledTaskAction -Execute "cmd.exe" `
    -Argument "/c set PYTHONUTF8=1&& `"$PythonExe`" `"$ScriptName`" > `"$LogFile`" 2>&1" `
    -WorkingDirectory $WorkDir

$trigger  = New-ScheduledTaskTrigger -Weekly `
    -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At 7:00AM
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 12)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Description "Weekday 7:00 AM PT scangoo v15 scan" -Force | Out-Null

Write-Host "Task '$TaskName' registered. Next run:" -ForegroundColor Green
(Get-ScheduledTaskInfo -TaskName $TaskName).NextRunTime
