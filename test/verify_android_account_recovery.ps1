param([string]$Serial = 'emulator-5554')
$ErrorActionPreference = 'Stop'
$workspace = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
if ((Split-Path -Qualifier $workspace) -ne 'D:') { throw 'Keep verification runtimes and caches on D:' }
if ($Serial -notmatch '^emulator-\d+$') { throw 'Use a disposable emulator; this test clears the app login' }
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
if ((& $adb -s $Serial get-state) -ne 'device' -or $LASTEXITCODE -ne 0) { throw 'Start the disposable emulator first' }
if (Get-NetTCPConnection -LocalPort 18000 -State Listen -ErrorAction SilentlyContinue) { throw 'Port 18000 is occupied; do not reuse an existing database' }
$directory = Join-Path $env:TEMP ("native-account-" + [Guid]::NewGuid().ToString('N'))
$backend = $null
$profileAttempted = $false
$artifacts = @('app/build/outputs/apk/debug/app-debug.apk', 'app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk')
function Install-TestArtifacts {
    foreach ($artifact in $artifacts) {
        & $adb -s $Serial install -r $artifact
        if ($LASTEXITCODE -ne 0) { throw "Failed to install $artifact" }
    }
}
function Remove-TestInstallation {
    foreach ($package in @('com.example.help_stu_agent.test', 'com.example.help_stu_agent')) {
        $result = & $adb -s $Serial uninstall $package
        if ($LASTEXITCODE -ne 0 -or ($result -join "`n") -notmatch '(?m)^Success\r?$') { throw "Failed to uninstall $package" }
    }
}
function Invoke-Acceptance([string]$Method, [string]$Phase = '') {
    $arguments = @('-s', $Serial, 'shell', 'am', 'instrument', '-w', '-r', '-e', 'class', "com.example.help_stu_agent.AccountRecoveryRuntimeTest#$Method")
    if ($Phase) { $arguments += @('-e', 'reinstallPhase', $Phase) }
    $result = & $adb @arguments com.example.help_stu_agent.test/androidx.test.runner.AndroidJUnitRunner
    $runnerExit = $LASTEXITCODE
    $result | Tee-Object -FilePath (Join-Path $env:TEMP 'android-account-recovery.log') -Append
    if ($runnerExit -ne 0 -or ($result -join "`n") -notmatch '(?m)^OK \(1 test\)\r?$') {
        throw "Real HTTP/SQL acceptance failed: $Method $Phase; inspect android-account-recovery.log"
    }
}
Push-Location (Join-Path $workspace 'help_stu_agent')
try {
    $fixture = Join-Path $workspace 'test/native_account_backend.py'
    $backend = Start-Process -FilePath $python -ArgumentList @('"' + $fixture + '"', '"' + $directory + '"') -PassThru -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $env:TEMP 'native-account.stdout.log') `
        -RedirectStandardError (Join-Path $env:TEMP 'native-account.stderr.log')
    $ready = $false
    for ($attempt = 0; $attempt -lt 60; $attempt++) {
        if ($backend.HasExited) { throw 'Isolated backend exited; inspect native-account.stderr.log' }
        try {
            $ready = (Invoke-WebRequest 'http://127.0.0.1:18000/' -UseBasicParsing -TimeoutSec 1).StatusCode -eq 200
        } catch { $ready = $false }
        if ($ready) { break }
        Start-Sleep -Milliseconds 250
    }
    if (-not $ready) { throw 'Isolated backend did not become ready' }
    $profileAttempted = $true
    & $gradle --offline :app:assembleDebug :app:assembleDebugAndroidTest '-PLEARNING_API_BASE_URL=http://10.0.2.2:18000/'
    if ($LASTEXITCODE -ne 0) { throw 'Account acceptance APK build failed' }
    Install-TestArtifacts
    Set-Content -LiteralPath (Join-Path $env:TEMP 'android-account-recovery.log') -Value ''
    Invoke-Acceptance 'committedLostReceiptsRecoverThenFreshPhoneRestoresOnlyItsAccountIncludingImages'
    Remove-TestInstallation
    Install-TestArtifacts
    Invoke-Acceptance 'realReinstallRestoresThroughProductionRepositories' 'seed'
    Remove-TestInstallation
    Install-TestArtifacts
    Invoke-Acceptance 'realReinstallRestoresThroughProductionRepositories' 'restore'
} finally {
    try {
        if ($backend -and -not $backend.HasExited) { Stop-Process -Id $backend.Id -Force }
        if ($profileAttempted) {
            # Never leave the user-facing APK pointing at the temporary test server.
            & $gradle --offline :app:testDebugUnitTest :app:assembleDebug :app:assembleDebugAndroidTest
            if ($LASTEXITCODE -ne 0) { throw 'Default APK restoration failed; rebuild without the test endpoint property' }
            Install-TestArtifacts
            $cleared = & $adb -s $Serial shell pm clear com.example.help_stu_agent
            if ($LASTEXITCODE -ne 0 -or ($cleared -join "`n") -notmatch '(?m)^Success\r?$') { throw 'Failed to clear isolated acceptance data after restoring the default APK' }
        }
    } finally { Pop-Location }
}
