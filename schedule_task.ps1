# Creates the Windows scheduled task "MAK Alpha Dashboard" (Mon-Fri 7:30 PM).
# If the PC was off at that time, it runs as soon as the PC is back on.
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$bat = Join-Path $dir 'run_daily.bat'
$action   = New-ScheduledTaskAction -Execute ('"' + $bat + '"') -WorkingDirectory $dir
$trigger  = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At '7:30PM'
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 8) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName 'MAK Alpha Dashboard' -Action $action -Trigger $trigger -Settings $settings `
            -Description 'MAK Alpha - daily EOD refresh of the fundamental dashboard' -Force | Out-Null
Write-Host 'Scheduled task created: Mon-Fri 7:30 PM'
