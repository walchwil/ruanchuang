param([string]$Serial = 'emulator-5554')
$ErrorActionPreference = 'Stop'
if ($Serial -notmatch '^emulator-\d+$') { throw 'Use a disposable emulator; these tests modify storage and login state' }
$workspace = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
if ((Split-Path -Qualifier $workspace) -ne 'D:') { throw 'Keep verification runtimes and caches on D:' }
$env:JAVA_HOME = Join-Path $workspace '.jdk/dist/jdk-17.0.20.1+1'
$env:ANDROID_HOME = Join-Path $workspace 'android-sdk'
$env:ANDROID_USER_HOME = Join-Path $workspace '.android'
$env:ANDROID_AVD_HOME = Join-Path $workspace '.android/avd'
$env:GRADLE_USER_HOME = Join-Path $workspace '.gradle-home'
$env:TEMP = Join-Path $workspace 'data/test'
$env:TMP = $env:TEMP
$adb = Join-Path $env:ANDROID_HOME 'platform-tools/adb.exe'
$gradle = Join-Path $env:GRADLE_USER_HOME 'gradle-dist/gradle-9.1.0/bin/gradle.bat'

# Requires a running test device/emulator and already cached build dependencies.
Push-Location (Join-Path $workspace 'help_stu_agent')
try {
    & $gradle --offline :app:testDebugUnitTest :app:assembleDebug :app:assembleDebugAndroidTest
    if ($LASTEXITCODE -ne 0) { throw 'Android build/JVM verification failed' }
    foreach ($artifact in @('app/build/outputs/apk/debug/app-debug.apk', 'app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk')) {
        & $adb -s $Serial install -r $artifact
        if ($LASTEXITCODE -ne 0) { throw "Failed to install $artifact" }
    }
    $result = & $adb -s $Serial shell am instrument -w -r -e class 'com.example.help_stu_agent.StorageRuntimeTest,com.example.help_stu_agent.DetailAccountRuntimeTest' com.example.help_stu_agent.test/androidx.test.runner.AndroidJUnitRunner
    $runnerExit = $LASTEXITCODE
    $result | Tee-Object -FilePath (Join-Path $env:TEMP 'android-storage-instrumentation.log')
    # adb can exit 0 when instrumentation fails; inspect the actual runner verdict.
    if ($runnerExit -ne 0 -or ($result -join "`n") -notmatch '(?m)^OK \(9 tests\)\r?$') {
        throw 'Native Android storage verification failed; inspect the saved instrumentation log'
    }
} finally { Pop-Location }
