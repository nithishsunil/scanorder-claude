# create_orders_task.ps1 - registers the weekday 7:20 AM (Pacific) order task for THIS folder.
# SIM/LIVE comes from auto_order.properties (mode = sim). The task always runs: auto_orders.py --submit
$TaskName  = "scangoo_claude_orders"
$PythonExe = "C:\Users\nithi\AppData\Local\Python\bin\python.exe"
$WorkDir   = $PSScriptRoot
$LogFile   = Join-Path $WorkDir "output\orders_log.txt"

if (-not (Test-Path $PythonExe))                                   { throw "Python not found: $PythonExe" }
if (-not (Test-Path (Join-Path $WorkDir "auto_orders.py")))        { throw "auto_orders.py not found in $WorkDir" }
if (-not (Test-Path (Join-Path $WorkDir "auto_order.properties"))) { throw "auto_order.properties not found in $WorkDir" }
New-Item -ItemType Directory -Force -Path (Join-Path $WorkDir "output") | Out-Null

$action = New-ScheduledTaskAction -Execute "cmd.exe" `
    -Argument "/c `"`"$PythonExe`" auto_orders.py --submit >> `"$LogFile`" 2>&1`"" `
    -WorkingDirectory $WorkDir
$trigger  = New-ScheduledTaskTrigger -Weekly `
    -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At 7:20AM
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Description "Place orders from scangoo v15 picks (7:20 AM PT, weekdays)" -Force | Out-Null
Write-Host "Task '$TaskName' registered. Next run:" -ForegroundColor Green
(Get-ScheduledTaskInfo -TaskName $TaskName).NextRunTime
