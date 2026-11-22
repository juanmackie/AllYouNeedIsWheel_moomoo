<#
.SYNOPSIS
  Read-only chores for Windows Task Scheduler. Signals only: no order, unlock, or modify call.

.DESCRIPTION
  -Task refresh  POST /api/run/refresh on the local app (a read-only scan; the same call as the
                 dashboard Refresh button). Needs the app and OpenD running; otherwise it fails
                 with a clear message and Task Scheduler records the failure.
  -Task replay   Run tools/replay_signals.py (query-only: daily candles and the history quota)
                 so _tmp/replay/report.* and /api/run/strategy-evidence stay current.
  -Install       Register both tasks for the current user. Times are local and have no default:
                 -RefreshAt may list several times (for example a post-close run and a warm-up
                 shortly before your evening review). -ReplayAt runs on -ReplayDay (default
                 Saturday, after Friday expiry).
  -Uninstall     Remove both tasks.

.EXAMPLE
  .\scripts\scheduled_jobs.ps1 -Install -RefreshAt '07:30','18:45' -ReplayAt '09:00'
  .\scripts\scheduled_jobs.ps1 -Task refresh
#>
[CmdletBinding(DefaultParameterSetName = 'Run')]
param(
    [Parameter(ParameterSetName = 'Run', Mandatory)][ValidateSet('refresh', 'replay')][string]$Task,
    [Parameter(ParameterSetName = 'Install', Mandatory)][switch]$Install,
    [Parameter(ParameterSetName = 'Install', Mandatory)][string[]]$RefreshAt,
    [Parameter(ParameterSetName = 'Install', Mandatory)][string]$ReplayAt,
    [Parameter(ParameterSetName = 'Install')][ValidateSet('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')][string]$ReplayDay = 'Saturday',
    [Parameter(ParameterSetName = 'Uninstall', Mandatory)][switch]$Uninstall,
    [string]$BaseUrl = 'http://127.0.0.1:8000'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$RepoRoot = Split-Path -Parent $PSScriptRoot
$TaskNames = @('AYNIWheel-Refresh', 'AYNIWheel-Replay')

function Invoke-Refresh {
    try {
        $health = Invoke-RestMethod -Uri "$BaseUrl/health" -Method Get -TimeoutSec 5
    } catch {
        throw "The app is not reachable at $BaseUrl. Start it first (start_local.ps1)."
    }
    if (-not $health.status) { throw "Unexpected /health response from $BaseUrl." }
    try {
        $result = Invoke-RestMethod -Uri "$BaseUrl/api/run/refresh" -Method Post -TimeoutSec 30
        Write-Output ($result | ConvertTo-Json -Compress)
    } catch {
        # 409 means a refresh is already running: nothing to do, not a failure.
        $code = if ($_.Exception.Response) { [int]$_.Exception.Response.StatusCode } else { 0 }
        if ($code -eq 409) { Write-Output 'A refresh is already running; nothing to do.'; return }
        throw
    }
}

function Invoke-Replay {
    Push-Location $RepoRoot
    try {
        & uv run python tools/replay_signals.py
        if ($LASTEXITCODE -ne 0) { throw "replay_signals.py exited with code $LASTEXITCODE." }
    } finally {
        Pop-Location
    }
}

function Register-Chore {
    param([string]$Name, [string]$Argument, $Triggers)
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' `
        -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" $Argument" -WorkingDirectory $RepoRoot
    Register-ScheduledTask -TaskName $Name -Action $action -Trigger $Triggers -Force | Out-Null
    Write-Output "Registered $Name"
}

if ($Install) {
    $weekdays = 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'
    $refreshTriggers = $RefreshAt | ForEach-Object { New-ScheduledTaskTrigger -Weekly -DaysOfWeek $weekdays -At $_ }
    Register-Chore -Name $TaskNames[0] -Argument '-Task refresh' -Triggers $refreshTriggers
    $replayTrigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $ReplayDay -At $ReplayAt
    Register-Chore -Name $TaskNames[1] -Argument '-Task replay' -Triggers $replayTrigger
} elseif ($Uninstall) {
    foreach ($name in $TaskNames) {
        Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
        Write-Output "Removed $name (if present)"
    }
} elseif ($Task -eq 'refresh') {
    Invoke-Refresh
} else {
    Invoke-Replay
}
