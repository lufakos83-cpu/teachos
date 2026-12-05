# Καταχωρεί το TeachOS στο Task Scheduler: ξεκινά με τη σύνδεσή σου στα Windows,
# τρέχει χωρίς παράθυρο και ξαναξεκινά αν σταματήσει.

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$TaskName = "TeachOS"
$uv = (Get-Command uv).Source

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -WindowStyle Hidden -Command `"Set-Location '$Root'; & '$uv' run teachos run`"" `
    -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Description "TeachOS: προσωπικό σύστημα διδασκαλίας" -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName
Write-Host "Η εργασία '$TaskName' καταχωρίστηκε και ξεκίνησε."
