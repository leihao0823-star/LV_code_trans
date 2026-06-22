# Run lv_trans from repo root (delegates to LVtoC_agent).
# Usage:
#   .\run_lv_trans.ps1 "Source_code\StarSimFPGA\Trans" --folder --config config\conversion.json --resume

$AgentRoot = Join-Path $PSScriptRoot "LVtoC_agent"
if (-not (Test-Path (Join-Path $AgentRoot "lv_trans"))) {
    Write-Error "LVtoC_agent/lv_trans not found. Run from LV_code_trans repo root."
    exit 1
}
Push-Location $AgentRoot
try {
    & python -m lv_trans @args
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
