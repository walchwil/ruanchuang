param([ValidateSet('cu126','cpu')][string]$TorchBackend = 'cu126')
$ErrorActionPreference = 'Stop'
$workspace = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$env:UV_CACHE_DIR = Join-Path $workspace '.uv-cache'
$env:PIP_CACHE_DIR = Join-Path $workspace '.cache/pip'
$env:TEMP = Join-Path $workspace 'data/test'
$env:TMP = $env:TEMP
$env:PYTHONPYCACHEPREFIX = Join-Path $env:TEMP 'pycache'
New-Item -ItemType Directory -Path $env:TEMP -Force | Out-Null
$python = Join-Path $workspace '.venv/Scripts/python.exe'
Push-Location $workspace
try {
    Write-Host "Installing $TorchBackend semantic retrieval dependencies in the project .venv on D:..."
    & uv pip install --python $python --torch-backend $TorchBackend 'sentence-transformers==5.1.2' "torch==2.8.0+$TorchBackend"
    if ($LASTEXITCODE -ne 0) { throw 'Semantic dependency installation failed' }
    Write-Host 'Preparing the Chinese BGE model under data/models on D:...'
    & $python -u -m knowledge_tree.check_runtime --download
    if ($LASTEXITCODE -ne 0) { throw 'Semantic model preparation failed' }
    $checkArguments = @('-u', '-m', 'knowledge_tree.check_runtime')
    if ($TorchBackend -ne 'cpu') { $checkArguments += '--require-cuda' }
    & $python @checkArguments
    if ($LASTEXITCODE -ne 0) { throw 'Offline semantic retrieval verification failed' }
} finally { Pop-Location }
