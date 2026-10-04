param([string]$SourceSerial = 'emulator-5554', [string]$DestinationSerial = 'emulator-5556')
$ErrorActionPreference = 'Stop'
$workspace = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
if ((Split-Path -Qualifier $workspace) -ne 'D:' -or $SourceSerial -notmatch '^emulator-\d+$' -or
    $DestinationSerial -notmatch '^emulator-\d+$' -or $SourceSerial -eq $DestinationSerial) {
    throw 'Use two distinct disposable emulators and D: storage; this test clears their app data'
}
$env:JAVA_HOME = Join-Path $workspace '.jdk/dist/jdk-17.0.20.1+1'
$env:ANDROID_HOME = Join-Path $workspace 'android-sdk'
$env:ANDROID_USER_HOME = Join-Path $workspace '.android'
$env:ANDROID_AVD_HOME = Join-Path $workspace '.android/avd'
$env:GRADLE_USER_HOME = Join-Path $workspace '.gradle-home'
$env:TEMP = Join-Path $workspace 'data/test'
$env:TMP = $env:TEMP
$env:PYTHONPYCACHEPREFIX = Join-Path $env:TEMP 'pycache'
$env:PYTHONWARNINGS = 'ignore'
$adb = Join-Path $env:ANDROID_HOME 'platform-tools/adb.exe'
$gradle = Join-Path $env:GRADLE_USER_HOME 'gradle-dist/gradle-9.1.0/bin/gradle.bat'
$python = Join-Path $workspace '.venv/Scripts/python.exe'
$devices = @($SourceSerial, $DestinationSerial)
$identities = @{}
$networkSettings = @{}
foreach ($serial in $devices) {
    if ((& $adb -s $serial get-state) -ne 'device' -or $LASTEXITCODE -ne 0) { throw "Start $serial first" }
    if ((& $adb -s $serial shell getprop sys.boot_completed).Trim() -ne '1' -or $LASTEXITCODE -ne 0) { throw "Wait for $serial to finish booting" }
    $identities[$serial] = (& $adb -s $serial shell settings get secure android_id).Trim()
    if ($LASTEXITCODE -ne 0 -or $identities[$serial] -notmatch '^[0-9a-f]{16}$') { throw "Cannot establish Android identity for $serial" }
    $networkSettings[$serial] = @{}
    foreach ($key in 'airplane_mode_on','wifi_on','mobile_data') {
        $networkSettings[$serial][$key] = (& $adb -s $serial shell settings get global $key).Trim()
        if ($LASTEXITCODE -ne 0) { throw "Cannot read $serial setting $key" }
    }
}
if ($identities[$SourceSerial] -eq $identities[$DestinationSerial]) { throw 'Android identities are identical; use independent AVD userdata' }
if (Get-NetTCPConnection -LocalPort 18000 -State Listen -ErrorAction SilentlyContinue) { throw 'Port 18000 is occupied; preserve the existing service' }
$directory = Join-Path $env:TEMP ('native-device-transfer-' + [Guid]::NewGuid().ToString('N'))
$log = Join-Path $env:TEMP 'android-device-transfer.log'
$backend = $null
$profileAttempted = $false
$artifacts = @('app/build/outputs/apk/debug/app-debug.apk','app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk')
function Install-Artifacts([string]$Serial) {
    foreach ($artifact in $artifacts) {
        & $adb -s $Serial install -r $artifact
        if ($LASTEXITCODE -ne 0) { throw "Cannot install $artifact on $Serial" }
    }
}
function Clear-TestData([string]$Serial) {
    $result = & $adb -s $Serial shell pm clear com.example.help_stu_agent
    if ($LASTEXITCODE -ne 0 -or ($result -join "`n") -notmatch '(?m)^Success\r?$') { throw "Cannot clear disposable $Serial data" }
}
function Set-Network([string]$Serial, [bool]$Connected) {
    $airplane = if ($Connected) { 'disable' } else { 'enable' }
    $service = if ($Connected) { 'enable' } else { 'disable' }
    & $adb -s $Serial shell cmd connectivity airplane-mode $airplane
    if ($LASTEXITCODE -ne 0) { throw "Cannot change $Serial airplane mode" }
    foreach ($kind in 'wifi','data') {
        & $adb -s $Serial shell svc $kind $service
        if ($LASTEXITCODE -ne 0) { throw "Cannot change $Serial $kind" }
    }
}
function Invoke-Phase([string]$Serial, [string]$Phase) {
    "Independent-device acceptance: $Serial / $Phase" | Tee-Object -FilePath $log -Append
    $result = & $adb -s $Serial shell am instrument -w -r -e reinstallPhase $Phase `
        -e class 'com.example.help_stu_agent.AccountRecoveryRuntimeTest#realReinstallRestoresThroughProductionRepositories' com.example.help_stu_agent.test/androidx.test.runner.AndroidJUnitRunner
    $runnerExit = $LASTEXITCODE
    $result | Tee-Object -FilePath $log -Append
    if ($runnerExit -ne 0 -or ($result -join "`n") -notmatch '(?m)^OK \(1 test\)\r?$') { throw "Independent-device acceptance failed: $Serial/$Phase" }
}
Push-Location (Join-Path $workspace 'help_stu_agent')
try {
    [ordered]@{fixture=$directory;source=$SourceSerial;destination=$DestinationSerial;passed=$false} |
        ConvertTo-Json | Set-Content -LiteralPath (Join-Path $env:TEMP 'android-device-transfer.json') -Encoding utf8
    $fixture = Join-Path $workspace 'test/native_account_backend.py'
    $backend = Start-Process -FilePath $python -ArgumentList @('"' + $fixture + '"','"' + $directory + '"') -PassThru -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $env:TEMP 'native-device-transfer.stdout.log') `
        -RedirectStandardError (Join-Path $env:TEMP 'native-device-transfer.stderr.log')
    $ready = $false
    for ($attempt = 0; $attempt -lt 60; $attempt++) {
        if ($backend.HasExited) { throw 'Isolated backend exited' }
        try { $ready = (Invoke-WebRequest 'http://127.0.0.1:18000/' -UseBasicParsing -TimeoutSec 1).StatusCode -eq 200 } catch { $ready = $false }
        if ($ready) { break }
        Start-Sleep -Milliseconds 250
    }
    if (-not $ready) { throw 'Isolated backend did not become ready' }
    $profileAttempted = $true
    & $gradle --offline :app:assembleDebug :app:assembleDebugAndroidTest '-PLEARNING_API_BASE_URL=http://10.0.2.2:18000/'
    if ($LASTEXITCODE -ne 0) { throw 'Device transfer APK build failed' }
    foreach ($serial in $devices) { Install-Artifacts $serial; Clear-TestData $serial; Set-Network $serial $true }
    Set-Content -LiteralPath $log -Value ''
    Invoke-Phase $SourceSerial 'seed'
    # Preserve the source's actual private files/Room/DataStore, but make it unavailable to the destination.
    Set-Network $SourceSerial $false
    & $adb -s $SourceSerial shell am force-stop com.example.help_stu_agent
    if ($LASTEXITCODE -ne 0) { throw 'Cannot stop the source app' }
    & $adb -s $SourceSerial shell run-as com.example.help_stu_agent test -f files/native-reinstall-marker
    if ($LASTEXITCODE -ne 0) { throw 'Source private-data marker is absent' }
    Invoke-Phase $DestinationSerial 'restore'
    & $adb -s $SourceSerial shell run-as com.example.help_stu_agent test -f files/native-reinstall-marker
    if ($LASTEXITCODE -ne 0) { throw 'Destination recovery unexpectedly altered the source private files' }
    [ordered]@{fixture=$directory;source=$SourceSerial;destination=$DestinationSerial;source_android_id=$identities[$SourceSerial];
        destination_android_id=$identities[$DestinationSerial];source_stopped_offline=$true;native_phases=2;passed=$true} |
        ConvertTo-Json | Set-Content -LiteralPath (Join-Path $env:TEMP 'android-device-transfer.json') -Encoding utf8
} finally {
    try {
        if ($backend -and -not $backend.HasExited) { Stop-Process -Id $backend.Id -Force }
        if ($profileAttempted) {
            & $gradle --offline :app:testDebugUnitTest :app:assembleDebug :app:assembleDebugAndroidTest
            if ($LASTEXITCODE -ne 0) { throw 'Default APK restoration failed' }
            foreach ($serial in $devices) { Install-Artifacts $serial; Clear-TestData $serial }
        }
    } finally {
        foreach ($serial in $devices) {
            $airplane = if ($networkSettings[$serial]['airplane_mode_on'] -eq '1') { 'enable' } else { 'disable' }
            & $adb -s $serial shell cmd connectivity airplane-mode $airplane
            foreach ($pair in @(@('wifi','wifi_on'),@('data','mobile_data'))) {
                $mode = if ($networkSettings[$serial][$pair[1]] -eq '0') { 'disable' } else { 'enable' }
                & $adb -s $serial shell svc $pair[0] $mode
            }
        }
        Pop-Location
    }
}
