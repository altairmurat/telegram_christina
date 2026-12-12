$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

$AicommPython = "C:\Users\user\Desktop\project_aicommunity\.venv\Scripts\python.exe"
if (Test-Path $AicommPython) {
    Write-Host "[Christina Council] Launching worker with project_aicommunity .venv (google-antigravity SDK + Claude CLI)..." -ForegroundColor Cyan
    & $AicommPython "$PSScriptRoot\local_council_worker.py" @args
} else {
    Write-Host "[Christina Council] Launching worker with system Python..." -ForegroundColor Cyan
    python "$PSScriptRoot\local_council_worker.py" @args
}
