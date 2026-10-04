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
    if ($LASTEXITCODE -ne 0) { throw "Cannot read emulator setting $key" }
}
function Clear-TestData {
    $result = & $adb -s $Serial shell pm clear com.example.help_stu_agent
    if ($LASTEXITCODE -ne 0 -or ($result -join "`n") -notmatch '(?m)^Success\r?$') { throw 'Cannot clear disposable test data' }
}
function Invoke-GrantTest([string]$Method, [string]$Phase = 'main') {
    $result = & $adb -s $Serial shell am instrument -w -r -e phase $Phase -e class "com.example.help_stu_agent.ImportUriPermissionRuntimeTest#$Method" com.example.help_stu_agent.test/androidx.test.runner.AndroidJUnitRunner
    $runnerExit = $LASTEXITCODE
    $result | Tee-Object -FilePath (Join-Path $env:TEMP "android-import-permissions-$Method-$Phase.log")
    if ($runnerExit -ne 0 -or ($result -join "`n") -notmatch '(?m)^OK \(1 test\)\r?$') { throw "Native import permission check failed: $Method/$Phase" }
}
Push-Location (Join-Path $workspace 'help_stu_agent')
try {
    & $gradle --offline :app:testDebugUnitTest :app:assembleDebug :app:assembleDebugAndroidTest
    if ($LASTEXITCODE -ne 0) { throw 'Import permission APK build failed' }
    foreach ($artifact in 'app/build/outputs/apk/debug/app-debug.apk','app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk') {
        & $adb -s $Serial install -r $artifact
        if ($LASTEXITCODE -ne 0) { throw "Cannot install $artifact" }
    }
    & $adb -s $Serial shell cmd connectivity airplane-mode enable
    if ($LASTEXITCODE -ne 0) { throw 'Cannot put emulator offline' }
    foreach ($kind in 'wifi','data') {
        & $adb -s $Serial shell svc $kind disable
        if ($LASTEXITCODE -ne 0) { throw "Cannot disable emulator $kind" }
    }
    foreach ($method in 'sharedPdfAndPhotoAcrossAccountsKeepGrantUntilEveryCopyIsVerified','failedCopiesCorruptionAndCancellationRespectRemainingReferences') {
        Clear-TestData
        Invoke-GrantTest $method
    }
    Clear-TestData
    Invoke-GrantTest 'journalSurvivesProcessDeathBeforeIntentPublication' 'prime'
    & $adb -s $Serial shell am force-stop com.example.help_stu_agent
    if ($LASTEXITCODE -ne 0) { throw 'Cannot force-stop the test app' }
    Invoke-GrantTest 'journalSurvivesProcessDeathBeforeIntentPublication' 'recover'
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
