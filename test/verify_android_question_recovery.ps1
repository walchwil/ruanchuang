param([string]$Serial = 'emulator-5554')
$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot 'verify_android_workflow_recovery.ps1') -Serial $Serial -Workflow question
