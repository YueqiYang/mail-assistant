param([Parameter(Mandatory=$true)][string]$Pythonw, [switch]$Remove, [string]$ConfigurationFile, [switch]$Preview)
$ErrorActionPreference = 'Stop'
$assistantDirectory = $PSScriptRoot
if (-not $ConfigurationFile) { $ConfigurationFile = Join-Path $assistantDirectory 'config.json' }
$assistantConfiguration = Get-Content -LiteralPath $ConfigurationFile -Raw -Encoding UTF8 | ConvertFrom-Json
$assistantTaskName = $assistantConfiguration.task_name
if ($Remove) {
    Unregister-ScheduledTask -TaskName $assistantTaskName -Confirm:$false -ErrorAction SilentlyContinue
    exit
}
if (-not $assistantConfiguration.handover_completed) { throw '尚未完成旧任务切换，不能启用后台计划。' }
if ((Get-TimeZone).Id -ne 'China Standard Time') { throw 'Windows 时区应为北京时间；请先调整时区。' }
if (-not (Test-Path -LiteralPath $Pythonw)) { throw '找不到 Python 后台运行程序。' }
$assistantArguments = '"' + (Join-Path $assistantDirectory 'main.py') + '" --tick'
$assistantAction = New-ScheduledTaskAction -Execute $Pythonw -Argument $assistantArguments -WorkingDirectory $assistantDirectory
$assistantTriggers = [System.Collections.Generic.List[object]]::new()
$assistantSeen = @{}
if ($assistantConfiguration.preferences) {
    $assistantSchedules = @($assistantConfiguration.preferences.schedules.star_check, $assistantConfiguration.preferences.schedules.daily_scan, $assistantConfiguration.preferences.schedules.literature)
} else {
    $assistantSchedules = @([pscustomobject]@{enabled=$true;frequency='daily';times=$assistantConfiguration.email_check_times;interval_days=1;weekdays=@()})
}
$assistantDayNames = @('Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday')
foreach ($assistantSchedule in $assistantSchedules) {
    if (-not $assistantSchedule.enabled) { continue }
    foreach ($assistantClock in $assistantSchedule.times) {
        if ($assistantSchedule.frequency -eq 'weekdays' -or $assistantSchedule.frequency -eq 'weekly') {
            $assistantDays = if ($assistantSchedule.frequency -eq 'weekdays') { @('Monday','Tuesday','Wednesday','Thursday','Friday') } else { @($assistantSchedule.weekdays | ForEach-Object { $assistantDayNames[[int]$_] }) }
            $assistantTrigger = New-ScheduledTaskTrigger -Weekly -WeeksInterval 1 -DaysOfWeek $assistantDays -At $assistantClock
        } elseif ($assistantSchedule.frequency -eq 'interval') {
            $assistantAnchor = [datetimeoffset]::Parse($assistantSchedule.effective_at).ToLocalTime().Date
            $assistantAt = $assistantAnchor.Add([timespan]::Parse($assistantClock))
            $assistantTrigger = New-ScheduledTaskTrigger -Daily -DaysInterval $assistantSchedule.interval_days -At $assistantAt
        } else {
            $assistantTrigger = New-ScheduledTaskTrigger -Daily -At $assistantClock
        }
        $assistantAnchorKey = if ($assistantTrigger.DaysInterval -gt 1) { ([datetimeoffset]::Parse($assistantTrigger.StartBoundary)).ToLocalTime().Date.ToString('yyyy-MM-dd') } else { '' }
        $assistantKey = "$($assistantTrigger.CimClass.CimClassName)|$assistantClock|$($assistantTrigger.DaysInterval)|$($assistantTrigger.WeeksInterval)|$($assistantTrigger.DaysOfWeek)|$assistantAnchorKey"
        if ($assistantSeen.ContainsKey($assistantKey)) { continue }
        $assistantSeen[$assistantKey] = $true
        $assistantTriggers.Add($assistantTrigger)
    }
}
$assistantTriggers.Add((New-ScheduledTaskTrigger -AtLogOn -User ([System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value)))
$assistantSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 2)
$assistantPrincipal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
if ($Preview) {
    @($assistantTriggers | ForEach-Object { [pscustomobject]@{Type=$_.CimClass.CimClassName;StartBoundary=$_.StartBoundary;DaysInterval=$_.DaysInterval;WeeksInterval=$_.WeeksInterval;DaysOfWeek=$_.DaysOfWeek;UserId=$_.UserId} }) | ConvertTo-Json -Depth 3 -Compress
    exit
}
Register-ScheduledTask -TaskName $assistantTaskName -Action $assistantAction -Trigger $assistantTriggers.ToArray() -Settings $assistantSettings -Principal $assistantPrincipal -Description '按邮件助手个性化设置检查邮件、待办和文献；漏跑等待确认。' -Force | Out-Null
$assistantSaved = Get-ScheduledTask -TaskName $assistantTaskName
if ($assistantSaved.Actions[0].Execute -ne $Pythonw -or $assistantSaved.Actions[0].Arguments -ne $assistantArguments -or $assistantSaved.Triggers.Count -ne $assistantTriggers.Count) { throw '后台计划读回验证失败。' }
for ($assistantIndex=0; $assistantIndex -lt $assistantTriggers.Count; $assistantIndex++) {
    $assistantExpected = $assistantTriggers[$assistantIndex]
    $assistantActual = $assistantSaved.Triggers[$assistantIndex]
    foreach ($assistantField in @('DaysInterval','WeeksInterval','DaysOfWeek')) {
        if ($null -ne $assistantExpected.$assistantField -and [string]$assistantExpected.$assistantField -ne [string]$assistantActual.$assistantField) { throw "计划字段读回验证失败：$assistantField" }
    }
    if ($assistantExpected.StartBoundary -and [datetimeoffset]::Parse($assistantExpected.StartBoundary).UtcDateTime -ne [datetimeoffset]::Parse($assistantActual.StartBoundary).UtcDateTime) { throw '计划执行时间读回验证失败。' }
    if ($assistantExpected.UserId) {
        $assistantExpectedSid = if ($assistantExpected.UserId -like 'S-1-*') { $assistantExpected.UserId } else { ([System.Security.Principal.NTAccount]::new($assistantExpected.UserId)).Translate([System.Security.Principal.SecurityIdentifier]).Value }
        $assistantActualSid = if ($assistantActual.UserId -like 'S-1-*') { $assistantActual.UserId } else { ([System.Security.Principal.NTAccount]::new($assistantActual.UserId)).Translate([System.Security.Principal.SecurityIdentifier]).Value }
        if ($assistantExpectedSid -ne $assistantActualSid) { throw '计划登录账号读回验证失败。' }
    }
}
Write-Output 'Windows 计划已保存并读回验证。'
