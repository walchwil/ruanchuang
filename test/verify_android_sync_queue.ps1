param([string]$Serial = 'emulator-5554')
$ErrorActionPreference = 'Stop'
$workspace = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
if ((Split-Path -Qualifier $workspace) -ne 'D:' -or $Serial -notmatch '^emulator-\d+$') { throw 'Use a disposable emulator and D: storage' }
$env:JAVA_HOME = Join-Path $workspace '.jdk/dist/jdk-17.0.20.1+1'
$env:ANDROID_HOME = Join-Path $workspace 'android-sdk'
$env:ANDROID_USER_HOME = Join-Path $workspace '.android'
$env:ANDROID_AVD_HOME = Join-Path $workspace '.android/avd'
$env:GRADLE_USER_HOME = Join-Path $workspace '.gradle-home'
$env:TEMP = Join-Path $workspace 'data/test'
$env:TMP = $env:TEMP
$adb = Join-Path $env:ANDROID_HOME 'platform-tools/adb.exe'
$gradle = Join-Path $env:GRADLE_USER_HOME 'gradle-dist/gradle-9.1.0/bin/gradle.bat'
if ((& $adb -s $Serial get-state) -ne 'device' -or $LASTEXITCODE -ne 0) { throw 'Start the disposable emulator first' }
$settings = @{}
foreach ($key in 'airplane_mode_on','wifi_on','mobile_data') {
    $settings[$key] = (& $adb -s $Serial shell settings get global $key).Trim()
    if ($LASTEXITCODE -ne 0) { throw "Cannot read emulator network setting $key" }
}
function Clear-TestData {
    $result = & $adb -s $Serial shell pm clear com.example.help_stu_agent
    if ($LASTEXITCODE -ne 0 -or ($result -join "`n") -notmatch '(?m)^Success\r?$') { throw 'Cannot clear the disposable test installation' }
}
Push-Location (Join-Path $workspace 'help_stu_agent')
try {
    & $gradle --offline :app:testDebugUnitTest :app:assembleDebug :app:assembleDebugAndroidTest
    if ($LASTEXITCODE -ne 0) { throw 'Sync queue default APK build failed' }
    foreach ($artifact in 'app/build/outputs/apk/debug/app-debug.apk','app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk') {
        & $adb -s $Serial install -r $artifact
        if ($LASTEXITCODE -ne 0) { throw "Cannot install $artifact" }
    }
    Clear-TestData
    & $adb -s $Serial shell cmd connectivity airplane-mode enable
    if ($LASTEXITCODE -ne 0) { throw 'Cannot put the emulator offline' }
    foreach ($kind in 'wifi','data') {
        & $adb -s $Serial shell svc $kind disable
        if ($LASTEXITCODE -ne 0) { throw "Cannot disable emulator $kind" }
    }
    $result = & $adb -s $Serial shell am instrument -w -r -e class com.example.help_stu_agent.SyncQueueRuntimeTest com.example.help_stu_agent.test/androidx.test.runner.AndroidJUnitRunner
    $runnerExit = $LASTEXITCODE
    $result | Tee-Object -FilePath (Join-Path $env:TEMP 'android-sync-queue.log')
    if ($runnerExit -ne 0 -or ($result -join "`n") -notmatch '(?m)^OK \(2 tests\)\r?$') { throw 'Native sync queue acceptance failed; inspect android-sync-queue.log' }
} finally {
    try { Clear-TestData } finally {
        $airplane = if ($settings['airplane_mode_on'] -eq '1') { 'enable' } else { 'disable' }
        & $adb -s $Serial shell cmd connectivity airplane-mode $airplane
        foreach ($pair in @(@('wifi','wifi_on'), @('data','mobile_data'))) {
            $mode = if ($settings[$pair[1]] -eq '0') { 'disable' } else { 'enable' }
            & $adb -s $Serial shell svc $pair[0] $mode
        }
        Pop-Location
    }
}
