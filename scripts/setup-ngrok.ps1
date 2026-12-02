$ErrorActionPreference = 'Stop'
$workspace = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$tools = Join-Path $workspace '.tools'
New-Item -ItemType Directory -Path $tools -Force | Out-Null
if (!(Test-Path (Join-Path $tools 'ngrok.exe'))) { throw 'Install the official Windows ngrok agent in .tools/ngrok.exe first' }
$domain = (Read-Host 'Assigned dev domain from dashboard.ngrok.com/domains (hostname only)').Trim()
if ($domain -notmatch '^[a-zA-Z0-9.-]+\.ngrok-free\.(app|dev)$') { throw 'Use your assigned ngrok dev domain' }
$secret = Read-Host 'ngrok authtoken from dashboard (hidden; do not paste into chat)' -AsSecureString
$token = [System.Net.NetworkCredential]::new('', $secret).Password
try {
    if ($token -notmatch '^[a-zA-Z0-9_-]+$') { throw 'Invalid authtoken format' }
    $config = "version: `"3`"`nagent:`n  authtoken: $token`n  web_addr: 127.0.0.1:4040`n"
    [IO.File]::WriteAllText((Join-Path $tools 'ngrok.yml'), $config, [Text.UTF8Encoding]::new($false))
    [IO.File]::WriteAllText((Join-Path $tools 'ngrok-domain.txt'), $domain, [Text.UTF8Encoding]::new($false))
} finally { $token = $null; $config = $null; $secret.Dispose() }
& (Join-Path $tools 'ngrok.exe') config check --config (Join-Path $tools 'ngrok.yml')
if ($LASTEXITCODE -ne 0) { throw 'ngrok configuration validation failed' }
Write-Output 'Configured on D:. Start with ./scripts/start-demo.ps1 -Tunnel ngrok'
