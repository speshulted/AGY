<#
.SYNOPSIS
  Registers a Windows Task Scheduler job to run Equity Pulse Stage 1 every weekday at 08:00 AM.
.DESCRIPTION
  Runs grade-ledger, ingest, and screen from the project .venv.
  For full multi-agent runs (Stage 1 -> Stage 2 -> Stage 3), use Antigravity's /automation command
  with schedule '0 8 * * 1-5' (America/New_York) pointing at workflows/daily_scan.py.
#>
param(
    [string]$TaskName = "EquityPulseDailyScan",
    [switch]$IncludeSchwabReauth,
    [string]$SchwabReauthTaskName = "EquityPulseSchwabReauth",
    [switch]$DryRun
)

$RepoDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonExe = Join-Path $RepoDir ".venv\Scripts\python.exe"
$Cmd = "Set-Location '$RepoDir'; & '$PythonExe' -m src.cli grade-ledger; & '$PythonExe' -m src.cli ingest; & '$PythonExe' -m src.cli screen"
$ReauthCmd = "Set-Location '$RepoDir'; & '$PythonExe' -m src.cli schwab-reauth-check --open-browser --warn-hours 36"

if ($DryRun) {
    Write-Host "TaskName: $TaskName"
    Write-Host "Schedule: Weekdays at 08:00 local time"
    Write-Host "Command : pwsh -NoProfile -Command `"$Cmd`""
    if ($IncludeSchwabReauth) {
        Write-Host ""
        Write-Host "TaskName: $SchwabReauthTaskName"
        Write-Host "Schedule: Every 6 days at 07:30 local time (before Schwab 7-day refresh token expires)"
        Write-Host "Command : pwsh -NoProfile -Command `"$ReauthCmd`""
    }
    exit 0
}

$Action = New-ScheduledTaskAction -Execute "pwsh.exe" -Argument "-NoProfile -WindowStyle Hidden -Command `"$Cmd`""
$Trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At 8:00AM
Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Description "Equity Pulse Daily Research Scan (research-only)" -Force
Write-Host "Registered Windows Scheduled Task '$TaskName' for weekdays at 08:00."

if ($IncludeSchwabReauth) {
    $ReauthAction = New-ScheduledTaskAction -Execute "pwsh.exe" -Argument "-NoProfile -NoExit -Command `"$ReauthCmd`""
    $ReauthTrigger = New-ScheduledTaskTrigger -Daily -DaysInterval 6 -At 7:30AM
    Register-ScheduledTask -TaskName $SchwabReauthTaskName -Action $ReauthAction -Trigger $ReauthTrigger -Description "Equity Pulse Schwab 7-Day OAuth Re-Auth Prompt (read-only)" -Force
    Write-Host "Registered Windows Scheduled Task '$SchwabReauthTaskName' every 6 days at 07:30."
}
