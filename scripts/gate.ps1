<#
.SYNOPSIS
  The release gate on Windows, the same steps as CI and `make gate`.

.DESCRIPTION
  1. ruff check and ruff format --check
  2. pytest (offline)
  3. python -m finops_agent.evals: golden set, retrieval, security cases, and the
     question-by-question comparison with finops_agent/evals/baselines/scripted.json
  Stops at the first failing step and exits with its code. Free: scripted models only.

.EXAMPLE
  ./scripts/gate.ps1
  ./scripts/gate.ps1 -Python .venv\Scripts\python.exe -SkipTests
#>
param(
    [string]$Python = "python",
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"

function Invoke-GateStep {
    param([string]$Name, [string[]]$Arguments)
    Write-Host "==> $Name" -ForegroundColor Cyan
    & $Python @Arguments
    if ($LASTEXITCODE -ne 0) {
        Write-Host "FAILED: $Name (exit $LASTEXITCODE)" -ForegroundColor Red
        exit $LASTEXITCODE
    }
}

Invoke-GateStep "ruff check" @("-m", "ruff", "check", "finops_agent", "tests")
Invoke-GateStep "ruff format --check" @("-m", "ruff", "format", "--check", "finops_agent", "tests")
if (-not $SkipTests) {
    Invoke-GateStep "pytest" @("-m", "pytest", "-q")
}
Invoke-GateStep "evaluation and release gate" @("-m", "finops_agent.evals")
Write-Host "Release gate passed." -ForegroundColor Green
