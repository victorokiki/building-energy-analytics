# Runs the agent evaluation (python -m bea.agent_eval) until it succeeds, then removes its own scheduled task.
# Windows Task Scheduler starts it daily and at log-on (task "Building energy agent evaluation").
# While the Anthropic account has no credit the API refuses the first request, so a failed try costs nothing.
# Log: logs\auto-eval.log. Results: results\agent_eval.json and runs\eval-<time>\.

$TaskName = 'Building energy agent evaluation'
$Repo = Split-Path -Parent $PSScriptRoot
Set-Location $Repo
New-Item -ItemType Directory -Force (Join-Path $Repo 'logs') | Out-Null
$Log = Join-Path $Repo 'logs\auto-eval.log'

function Write-Log([string]$Message) {
    "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $Message" | Out-File -Append -Encoding utf8 $Log
}

function Remove-OwnTask {
    try { Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop; Write-Log 'Scheduled task removed.' }
    catch { Write-Log "Could not remove the scheduled task: $($_.Exception.Message)" }
}

if (Test-Path 'results\agent_eval.json') {
    Write-Log 'The evaluation has already run.'
    Remove-OwnTask
    exit 0
}

# The key is kept as a user environment variable; a task started before it was set would not see it otherwise.
$env:ANTHROPIC_API_KEY = [Environment]::GetEnvironmentVariable('ANTHROPIC_API_KEY', 'User')
if (-not $env:ANTHROPIC_API_KEY) {
    Write-Log 'No ANTHROPIC_API_KEY set for this user; will try again next time.'
    exit 0
}

Write-Log 'Trying the evaluation.'
$Output = & (Join-Path $Repo '.venv\Scripts\python.exe') -m bea.agent_eval 2>&1 | Out-String
$Code = $LASTEXITCODE
Write-Log "Finished with exit code $Code."
$Output.Trim() | Out-File -Append -Encoding utf8 $Log

if ($Code -eq 0 -and (Test-Path 'results\agent_eval.json')) {
    Write-Log 'Evaluation complete: results in results\agent_eval.json.'
    Remove-OwnTask
} else {
    Write-Log 'Not done yet (most likely no credit); will try again next time.'
}
