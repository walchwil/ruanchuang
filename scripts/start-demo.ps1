param([ValidateSet('quick','ngrok','none')][string]$Tunnel = 'quick', [string]$Domain = '')
$ErrorActionPreference = 'Stop'
Write-Host '[1/4] Preparing local services. Keep this terminal open.'
$workspace = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$env:TEMP = Join-Path $workspace '.demo/temp'
$env:TMP = $env:TEMP
$env:PYTHONPYCACHEPREFIX = Join-Path $workspace '.demo/pycache'
$env:HF_HOME = Join-Path $workspace 'data/models/huggingface'
$env:TORCH_HOME = Join-Path $workspace 'data/models/torch'
New-Item -ItemType Directory -Path $env:TEMP -Force | Out-Null
if ($Tunnel -eq 'ngrok' -and !$Domain) {
    $Domain = (Get-Content (Join-Path $workspace '.tools/ngrok-domain.txt') -Raw).Trim()
}
Push-Location $workspace
try {
    Write-Host 'Checking knowledge retrieval before startup...'
    & (Join-Path $workspace '.venv/Scripts/python.exe') -u -m knowledge_tree.check_runtime
    if ($LASTEXITCODE -ne 0) { throw 'Knowledge retrieval is not ready; run scripts/setup-knowledge-tree.ps1 first' }
    $env:HF_HUB_OFFLINE = '1'
    $arguments = @('-u', '-m', 'run.public_demo', '--tunnel', $Tunnel)
    if ($Domain) { $arguments += @('--domain', $Domain) }
    & (Join-Path $workspace '.venv/Scripts/python.exe') @arguments
    if ($LASTEXITCODE -ne 0) { throw 'Demo startup failed; inspect .demo/*.log' }
} finally { Pop-Location }
