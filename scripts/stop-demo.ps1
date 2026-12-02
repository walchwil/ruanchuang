$ErrorActionPreference = 'Stop'
$workspace = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$runtime = Join-Path $workspace '.demo'
if (!(Test-Path (Join-Path $runtime 'state.json'))) { Write-Output 'No managed demo is running'; exit 0 }
$state = Get-Content (Join-Path $runtime 'state.json') -Raw | ConvertFrom-Json
$supervisor = Get-CimInstance Win32_Process -Filter "ProcessId=$($state.supervisor)"
if (!$supervisor -or $supervisor.CommandLine -notmatch 'run\.public_demo') { throw 'Stale supervisor state; inspect ports before restarting' }
[IO.File]::WriteAllText((Join-Path $runtime 'stop'), 'stop')
for ($attempt = 0; $attempt -lt 40; $attempt++) {
    if (!(Test-Path (Join-Path $runtime 'state.json'))) { Write-Output 'Demo services and tunnel stopped'; exit 0 }
    Start-Sleep -Milliseconds 500
}
throw 'Stop timed out; inspect .demo/*.log'
